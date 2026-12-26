"""Tempo and musical key estimates for DJs.

The separated stems make both jobs easier: tempo is read from the drums, key
from the bass and melody, so vocals and percussion don't blur either one.
These are estimates and the app labels them as such.
"""

from __future__ import annotations

import numpy as np

RATE = 22050  # half the stem rate, plenty for tempo and pitch
KEY_NAMES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
# Krumhansl-Kessler key profiles, starting at the tonic.
_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def to_mono(stereo: np.ndarray) -> np.ndarray:
    """Average to mono at half the sample rate, block by block."""
    usable = len(stereo) - len(stereo) % 2
    mono = np.empty(usable // 2, dtype=np.float32)
    block = 1 << 18
    for start in range(0, usable, block):
        part = np.asarray(stereo[start : min(start + block, usable)])
        mono[start // 2 : (start + len(part)) // 2] = part.reshape(-1, 4).mean(axis=1)
    return mono


def _spectra(mono: np.ndarray, fft: int, hop: int, block: int = 512):
    """Magnitude spectrogram, a block of frames at a time."""
    window = np.hanning(fft).astype(np.float32)
    frames = max(0, (len(mono) - fft) // hop + 1)
    for first in range(0, frames, block):
        count = min(block, frames - first)
        part = mono[first * hop : (first + count - 1) * hop + fft]
        windows = np.lib.stride_tricks.sliding_window_view(part, fft)[::hop]
        yield np.abs(np.fft.rfft(windows * window, axis=-1)).astype(np.float32)


def tempo(mono: np.ndarray, low: float = 70.0, high: float = 180.0) -> float | None:
    """Beats per minute, from how regularly the onsets repeat."""
    hop = 256
    fps = RATE / hop
    flux, previous = [], None
    for magnitude in _spectra(mono, 1024, hop):
        level = np.log1p(10 * magnitude)
        joined = level if previous is None else np.concatenate([previous, level])
        rise = np.maximum(np.diff(joined, axis=0), 0).sum(axis=1)
        flux.append(rise)
        previous = level[-1:]
    if not flux:
        return None
    onset = np.concatenate(flux)
    if len(onset) < fps * 8 or onset.max() <= 0:
        return None
    width = int(fps * 0.4) | 1
    onset = np.maximum(onset - np.convolve(onset, np.ones(width) / width, mode="same"), 0)

    size = 1 << int(np.ceil(np.log2(2 * len(onset))))
    spectrum = np.fft.rfft(onset, size)
    correlation = np.fft.irfft(spectrum * np.conj(spectrum), size)[: len(onset)]
    if correlation[0] <= 0:
        return None

    candidates = np.arange(low, high + 0.05, 0.1)
    lags = 60.0 * fps / candidates
    beats = np.arange(1, 17)[:, None]  # up to 16 beats ahead sharpens the estimate
    positions = beats * lags
    usable = positions < len(onset) / 2
    values = np.interp(positions, np.arange(len(correlation)), correlation)
    scores = (values * usable).sum(axis=0) / np.maximum(usable.sum(axis=0), 1)
    scores /= correlation[0]
    # When half and double tempo fit equally, prefer the one near dance tempos.
    scores *= np.exp(-0.5 * (np.log2(candidates / 124.0) / 0.9) ** 2)
    best = int(np.argmax(scores))
    if scores[best] < 0.03:
        return None
    value = float(candidates[best])
    return float(round(value)) if abs(value - round(value)) <= 0.15 else round(value, 1)


def key(mono: np.ndarray) -> tuple[str, str] | None:
    """(name, Camelot code) such as ('Am', '8A'), or None if there is no clear key."""
    fft = 8192
    frequencies = np.fft.rfftfreq(fft, 1 / RATE)
    used = (frequencies >= 55) & (frequencies <= 2000)
    midi = 69 + 12 * np.log2(frequencies[used] / 440.0)
    nearest = np.round(midi)
    weight = np.cos(np.pi * (midi - nearest)) ** 2
    classes = nearest.astype(int) % 12
    chroma = np.zeros(12)
    for magnitude in _spectra(mono, fft, fft // 2, block=64):
        energy = np.sqrt(magnitude[:, used]).sum(axis=0) * weight
        chroma += np.bincount(classes, weights=energy, minlength=12)
    if chroma.sum() <= 0 or chroma.std() / chroma.mean() < 0.02:
        return None
    scores = []
    for minor, profile in ((False, _MAJOR), (True, _MINOR)):
        for tonic in range(12):
            score = np.corrcoef(chroma, np.roll(profile, tonic))[0, 1]
            scores.append((float(score), tonic, minor))
    score, tonic, minor = max(scores)
    if score < 0.45:
        return None
    return KEY_NAMES[tonic] + ("m" if minor else ""), camelot(tonic, minor)


def camelot(tonic: int, minor: bool) -> str:
    major = (tonic + 3) % 12 if minor else tonic  # a minor key shares its relative major's number
    return f"{(major * 7 % 12 + 7) % 12 + 1}{'A' if minor else 'B'}"
