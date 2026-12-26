"""The two separation engines, both running on ONNX Runtime on the CPU.

`Htdemucs` (quality "best") is Meta's Hybrid Transformer Demucs. It splits well
and is slow on a Raspberry Pi. `Spleeter` (quality "quick") is Deezer's 4-stem
U-Net: many times faster, with more bleed between stems.

Both work through a track piece by piece and hand finished audio to `sink`, so
memory use does not grow with the length of the track.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
import onnxruntime as ort

#: sink(start_frame, {stem: float32 array of shape (frames, 2)})
Sink = Callable[[int, dict], None]
Progress = Callable[[float], None]


def _session(path: Path, threads: int) -> ort.InferenceSession:
    """Open a model with memory use kept low enough for a small machine.

    With ONNX Runtime's defaults, loading HTDemucs alone peaks above 6 GB.
    These three settings bring the whole run down to about 1.4 GB, at roughly a
    quarter more time per piece, with the same output.
    """
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.add_session_config_entry("optimization.disable_specified_optimizers", "ConstantFolding")
    return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


class Htdemucs:
    """Overlap-add exactly as `demucs.apply.apply_model` does it (shifts=0)."""

    SOURCES = ("drums", "bass", "other", "vocals")
    SEGMENT = 343980  # 7.8 s at 44.1 kHz, the length the model was trained on

    def __init__(self, model_path: Path, threads: int = 1, *, run=None, segment: int = SEGMENT,
                 overlap: float = 0.25):
        self.segment = segment
        self.stride = int((1 - overlap) * segment)
        if run is None:
            session = _session(model_path, threads)

            def run(x):
                return session.run(["stems"], {"mix": x[None]})[0][0]

        self._run = run

    def split(self, mix: np.ndarray, sink: Sink, progress: Progress) -> None:
        total = len(mix)
        mean, std = _mono_statistics(mix)
        length, stride = self.segment, self.stride
        half = length // 2
        weight = np.concatenate(
            [np.arange(1, half + 1), np.arange(length - half, 0, -1)]
        ).astype(np.float32)
        weight /= weight.max()

        summed = np.zeros((len(self.SOURCES), 2, length), dtype=np.float32)
        weights = np.zeros(length, dtype=np.float32)
        offsets = range(0, total, stride)
        for index, offset in enumerate(offsets):
            valid = min(length, total - offset)
            # A short last piece is centred in the window, padded with the real
            # audio before it where there is some.
            lead = (length - valid) // 2
            start = offset - lead
            first, last = max(0, start), min(total, start + length)
            piece = np.zeros((2, length), dtype=np.float32)
            piece[:, first - start : last - start] = ((mix[first:last] - mean) / std).T

            estimate = self._run(piece)[..., lead : lead + valid]
            summed[..., :valid] += estimate * weight[:valid]
            weights[:valid] += weight[:valid]

            done = total - offset if index == len(offsets) - 1 else stride
            block = summed[..., :done] / weights[:done] * std + mean
            sink(offset, {name: block[i].T for i, name in enumerate(self.SOURCES)})

            summed[..., : length - stride] = summed[..., stride:]
            summed[..., length - stride :] = 0
            weights[: length - stride] = weights[stride:]
            weights[length - stride :] = 0
            progress((index + 1) / len(offsets))


def _mono_statistics(mix: np.ndarray, block: int = 1 << 18) -> tuple[np.float32, np.float32]:
    """Mean and standard deviation of the mono signal, without loading it whole."""
    count, total, squares = 0, 0.0, 0.0
    for start in range(0, len(mix), block):
        mono = np.asarray(mix[start : start + block], dtype=np.float64).mean(axis=1)
        count += len(mono)
        total += mono.sum()
        squares += np.square(mono).sum()
    mean = total / count
    variance = max(0.0, (squares - count * mean * mean) / max(1, count - 1))
    return np.float32(mean), np.float32(np.sqrt(variance) + 1e-8)


class Spleeter:
    """Spleeter 4stems, 16 kHz variant: soft ratio masks on the mix's spectrogram.

    The networks only estimate magnitudes; the masks they imply are applied to
    the original complex spectrum, so the four stems add up to the input.
    """

    SOURCES = ("vocals", "drums", "bass", "other")
    FFT = 4096
    HOP = 1024
    FRAMES = 512  # frames the networks take at once
    BINS = 1536  # frequency bins modelled (up to about 16.5 kHz)

    def __init__(self, models_dir: Path, threads: int = 1, *, run=None):
        if run is None:
            sessions = {s: _session(models_dir / f"{s}.onnx", threads) for s in self.SOURCES}

            def run(stem, x):
                return sessions[stem].run(["y"], {"x": x})[0]

        self._run = run
        self._window = np.hanning(self.FFT + 1)[:-1].astype(np.float32)  # periodic Hann

    def split(self, mix: np.ndarray, sink: Sink, progress: Progress) -> None:
        fft, hop, per_block = self.FFT, self.HOP, self.FRAMES
        total = len(mix)
        pad = fft - hop  # leading silence, so the first samples reconstruct cleanly
        frames = -(-(pad + total) // hop)
        starts = range(0, frames, per_block)
        tail = fft - hop
        carry = np.zeros((len(self.SOURCES), 2, tail), dtype=np.float32)
        carry_weight = np.zeros(tail, dtype=np.float32)
        window = self._window

        for index, first_frame in enumerate(starts):
            count = min(per_block, frames - first_frame)
            origin = first_frame * hop  # position in the padded signal
            span = (count - 1) * hop + fft

            signal = np.zeros((2, span), dtype=np.float32)
            low, high = max(0, origin - pad), min(total, origin - pad + span)
            if high > low:
                signal[:, low + pad - origin : high + pad - origin] = mix[low:high].T
            windows = np.lib.stride_tricks.sliding_window_view(signal, fft, axis=1)[:, ::hop]
            spectrum = np.fft.rfft(windows * window, axis=-1).astype(np.complex64)

            magnitude = np.zeros((2, 1, per_block, self.BINS), dtype=np.float32)
            magnitude[:, 0, :count] = np.abs(spectrum[..., : self.BINS])
            # One bad value would spread to every stem through the shared mask.
            energy = [
                np.nan_to_num(self._run(s, magnitude)[:, 0, :count], posinf=0.0, neginf=0.0) ** 2
                for s in self.SOURCES
            ]
            denominator = sum(energy) + 1e-10

            summed = np.zeros((len(self.SOURCES), 2, span), dtype=np.float32)
            summed[..., :tail] = carry
            weights = np.zeros(span, dtype=np.float32)
            weights[:tail] = carry_weight
            for f in range(count):
                weights[f * hop : f * hop + fft] += window**2
            for i, part in enumerate(energy):
                mask = (part + 1e-10 / len(self.SOURCES)) / denominator
                # Above the modelled band, carry each frame's average share up.
                above = np.repeat(mask.mean(axis=-1, keepdims=True),
                                  spectrum.shape[-1] - self.BINS, axis=-1)
                masked = spectrum * np.concatenate([mask, above], axis=-1)
                pieces = np.fft.irfft(masked, n=fft, axis=-1).astype(np.float32) * window
                for f in range(count):
                    summed[i, :, f * hop : f * hop + fft] += pieces[:, f]

            last = index == len(starts) - 1
            done = span if last else count * hop
            start, stop = max(0, origin - pad), min(total, origin - pad + done)
            if stop > start:
                a, b = start + pad - origin, stop + pad - origin
                block = summed[..., a:b] / np.maximum(weights[a:b], 1e-8)
                sink(start, {name: block[i].T for i, name in enumerate(self.SOURCES)})
            if not last:
                carry = summed[..., done : done + tail].copy()
                carry_weight = weights[done : done + tail].copy()
            progress((index + 1) / len(starts))


class Engines:
    """Loads a model the first time it is needed and keeps it."""

    def __init__(self, models_dir: Path, threads: int):
        self.models_dir, self.threads = models_dir, threads
        self._loaded: dict = {}

    def get(self, quality: str):
        if quality not in self._loaded:
            if quality == "quick":
                engine = Spleeter(self.models_dir / "spleeter", self.threads)
            elif quality == "best":
                engine = Htdemucs(self.models_dir / "htdemucs.onnx", self.threads)
            else:
                raise ValueError(quality)
            self._loaded[quality] = engine
        return self._loaded[quality]
