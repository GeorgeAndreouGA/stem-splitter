"""Everything that goes through ffmpeg.

Uploaded files are untrusted, so every command that reads one is restricted to
local files and to a fixed list of audio containers. Without that, a playlist
disguised as an .mp3 could make ffmpeg read other files or open connections.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

import numpy as np

SAMPLE_RATE = 44100
CHANNELS = 2

# Music only. The list of containers ffmpeg may open matches it ("mov" is m4a).
UPLOAD_EXTENSIONS = (
    ".mp3", ".wav", ".flac", ".aif", ".aiff", ".m4a", ".aac", ".ogg", ".opus",
)
_DEMUXERS = "mp3,wav,flac,ogg,mov,aiff,aac"
_UNTRUSTED = ["-protocol_whitelist", "file,pipe", "-format_whitelist", _DEMUXERS]
_TAGS = ("title", "artist", "album", "album_artist", "genre", "date", "composer", "track", "bpm")
_COVER_CODECS = ("mjpeg", "png")

EXPORT_FORMATS = {
    "wav": ("wav", "audio/wav", ["-c:a", "pcm_s24le"]),
    "aiff": ("aiff", "audio/aiff", ["-c:a", "pcm_s24be", "-write_id3v2", "1"]),
    "flac": ("flac", "audio/flac", ["-c:a", "flac", "-sample_fmt", "s32",
                                    "-bits_per_raw_sample", "24"]),
    "mp3": ("mp3", "audio/mpeg", ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"]),
}
_COVER_FORMATS = ("aiff", "flac", "mp3")  # WAV has no standard place for artwork


class AudioError(Exception):
    """A problem with the file that is safe to show to the person who sent it."""


def _ffmpeg(*args: str) -> list[str]:
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]


def _run(command: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, capture_output=True, timeout=timeout, check=True)


def probe(path: Path) -> dict:
    """Read tags and check that this is music: it has sound and no video."""
    command = [
        "ffprobe", "-v", "error", *_UNTRUSTED,
        "-show_entries",
        "format_tags:stream=codec_type,codec_name:stream_tags:stream_disposition=attached_pic",
        "-of", "json", str(path),
    ]
    try:
        info = json.loads(_run(command, timeout=60).stdout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
        raise AudioError("This doesn't look like an audio file we can read.") from exc
    streams = info.get("streams", [])
    pictures = [s for s in streams if s.get("codec_type") == "video"]
    # Cover artwork shows up as a video stream too, marked as an attached picture.
    if not all(s.get("disposition", {}).get("attached_pic") for s in pictures):
        raise AudioError("This is a video. Only music files are accepted.")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio is None:
        raise AudioError("There is no audio in this file.")
    # Ogg and Opus keep their tags on the stream, other containers on the format.
    found = {**audio.get("tags", {}), **info.get("format", {}).get("tags", {})}
    found = {k.lower(): v for k, v in found.items()}
    tags = {k: _clean(found[k]) for k in _TAGS if _clean(found.get(k, ""))}
    cover = any(s.get("codec_name") in _COVER_CODECS for s in pictures)
    return {"tags": tags, "cover": cover}


def _clean(value: str) -> str:
    return "".join(c for c in str(value) if c.isprintable()).strip()[:300]


def decode(source: Path, destination: Path, max_seconds: int) -> int:
    """Write the track as raw 44.1 kHz stereo float32 and return its length in frames."""
    command = _ffmpeg(
        *_UNTRUSTED, "-i", str(source),
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE),
        "-t", str(max_seconds + 1),
        "-c:a", "pcm_f32le", "-f", "f32le", str(destination),
    )
    try:
        _run(command, timeout=900)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise AudioError("The audio could not be decoded. The file may be damaged.") from exc
    frames = destination.stat().st_size // (4 * CHANNELS)
    if frames > max_seconds * SAMPLE_RATE:
        raise AudioError(f"This track is longer than the {max_seconds // 60} minute limit.")
    if frames < SAMPLE_RATE // 2:
        raise AudioError("This track is shorter than half a second.")
    return frames


def open_raw(path: Path, mode: str = "r") -> np.ndarray:
    """Map a raw float32 file as (frames, 2) without loading it into memory."""
    return np.memmap(path, dtype=np.float32, mode=mode).reshape(-1, CHANNELS)


def _blocks(samples: np.ndarray, gain: float, block: int = 1 << 18) -> Iterable[bytes]:
    for start in range(0, len(samples), block):
        yield (np.asarray(samples[start : start + block]) * np.float32(gain)).tobytes()


def _encode(command: list[str], chunks: Iterable[bytes]) -> None:
    """Run an encoder, feeding it raw samples on standard input."""
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=errors)
        try:
            for chunk in chunks:
                process.stdin.write(chunk)
            process.stdin.close()
            if process.wait(timeout=900) != 0:
                errors.seek(0)
                raise RuntimeError(f"ffmpeg failed: {errors.read()[-2000:]!r}")
        except BrokenPipeError as exc:
            errors.seek(0)
            raise RuntimeError(f"ffmpeg stopped early: {errors.read()[-2000:]!r}") from exc
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _feed(command: list[str], samples: np.ndarray, gain: float) -> None:
    _encode(command, _blocks(samples, gain))


_RAW_INPUT = ["-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", "pipe:0"]


def write_master(
    samples: np.ndarray, destination: Path, *, gain: float, tags: dict, cover_from: Path | None
) -> None:
    """Store a stem as 24-bit FLAC, carrying the original tags and artwork."""
    metadata = []
    for key, value in tags.items():
        metadata += ["-metadata", f"{key}={value}"]
    codec = EXPORT_FORMATS["flac"][2]
    if cover_from is not None:
        command = _ffmpeg(
            *_RAW_INPUT, *_UNTRUSTED, "-i", str(cover_from),
            "-map", "0:a", "-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic",
            "-map_metadata", "-1", *metadata, *codec, str(destination),
        )
        try:
            _feed(command, samples, gain)
            return
        except RuntimeError:
            destination.unlink(missing_ok=True)  # odd artwork: keep the audio, drop the picture
    _feed(_ffmpeg(*_RAW_INPUT, "-map_metadata", "-1", *metadata, *codec, str(destination)),
          samples, gain)


def write_preview(samples: np.ndarray, destination: Path, *, gain: float) -> None:
    """A small MP3 for playing stems together in the browser."""
    _feed(_ffmpeg(*_RAW_INPUT, "-map_metadata", "-1", "-c:a", "libmp3lame", "-b:a", "160k",
                  str(destination)), samples, gain)


# Downloads run in the web container: one thread per ffmpeg keeps it well under
# the container's process limit.
_ONE_THREAD = ["-threads", "1", "-filter_threads", "1"]


def export(sources: Sequence[Path], destination: Path, fmt: str, title: str) -> None:
    """Convert our own FLAC stems (mixing them if there are several) for download."""
    extension, _, codec = EXPORT_FORMATS[fmt]
    assert destination.suffix == f".{extension}"
    cover = []
    if fmt in _COVER_FORMATS:
        cover = ["-map", "0:v?" if len(sources) == 1 else "1:v?",
                 "-c:v", "copy", "-disposition:v", "attached_pic"]
    output = [*cover, "-metadata", f"title={title}", *codec, "-threads", "1", str(destination)]
    if len(sources) == 1:
        command = _ffmpeg(*_ONE_THREAD, "-i", str(sources[0]), "-map", "0:a",
                          "-map_metadata", "0", *output)
        _run(command, timeout=900)
    else:
        # The stems are added up here rather than with ffmpeg's amix filter,
        # which can leave stretches of an input out of the mix.
        command = _ffmpeg(*_ONE_THREAD, *_RAW_INPUT, "-threads", "1", "-i", str(sources[0]),
                          "-map", "0:a", "-map_metadata", "1", *output)
        _encode(command, _summed(sources))


def _summed(sources: Sequence[Path], block_bytes: int = 1 << 20) -> Iterable[bytes]:
    """Decode the files side by side and yield their sample-by-sample sum."""
    decoders = []
    try:
        for source in sources:
            command = _ffmpeg(*_ONE_THREAD, "-i", str(source), "-map", "0:a", "-f", "f32le",
                              "pipe:1")
            # Its messages can quote tags, which don't belong in the logs.
            decoders.append(subprocess.Popen(command, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL))
        while True:
            blocks = [np.frombuffer(d.stdout.read(block_bytes), np.float32) for d in decoders]
            if not len(blocks[0]):
                break
            yield np.sum(blocks, axis=0, dtype=np.float32).tobytes()
        if any(d.wait(timeout=60) != 0 for d in decoders):
            raise RuntimeError("ffmpeg could not read a stem")
    finally:
        for decoder in decoders:
            if decoder.poll() is None:
                decoder.kill()
                decoder.wait()
            decoder.stdout.close()
