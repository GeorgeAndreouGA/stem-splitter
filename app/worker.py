"""Takes queued tracks one at a time and splits them.

This process is the only one that reads uploaded files, and in the Docker setup
it has no network at all.

    python -m app.worker
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import time
from pathlib import Path

import numpy as np

from . import analyze, audio
from .config import Settings, available_cpus
from .jobs import STEMS, JobGone, JobStore, write_json
from .separate import Engines

log = logging.getLogger("worker")

_SPLIT_START, _SPLIT_END = 0.03, 0.90  # share of the progress bar spent splitting
_BINS = 800


class Shutdown(Exception):
    pass


class Cancelled(Exception):
    """An "improve" was called off; the quick stems stay."""


class Worker:
    def __init__(self, settings: Settings, store: JobStore | None = None, engines=None):
        self.settings = settings
        self.store = store or JobStore(settings.data_dir)
        threads = settings.threads or available_cpus()
        self.engines = engines or Engines(settings.models_dir, threads)
        self.threads = threads
        self.stopping = False

    def run_forever(self, idle_seconds: float = 1.0) -> None:
        self.store.beat()
        self.store.recover_interrupted()
        log.info("ready threads=%d", self.threads)
        next_sweep = 0.0
        while not self.stopping:
            self.store.beat()
            if time.monotonic() >= next_sweep:
                for job_id in self.store.sweep(self.settings.retention_hours * 3600):
                    log.info("expired job=%s", job_id)
                next_sweep = time.monotonic() + 300
            if not self.run_once():
                time.sleep(idle_seconds)

    def run_once(self) -> bool:
        queue = self.store.queue()
        if not queue:
            return False
        self.process(queue[0])
        return True

    def process(self, job: dict) -> None:
        job_id, quality = job["id"], job["requested"]
        started = time.monotonic()
        try:
            if self.store.cancel_requested(job_id):
                self.store.keep_quick(job_id)
                return
            job = self.store.update(
                job_id, status="processing", stage="decoding", progress=0.0, eta_seconds=None,
                error=None, attempts=job["attempts"] + 1,
            )
            work = self.store.path(job_id) / "work"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            try:
                result = self._split(job, work)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            self.store.update(
                job_id, status="done", stage=None, progress=1.0, eta_seconds=None,
                quality=quality, finished_at=time.time(), **result,
            )
            if quality == "best":  # nothing left to redo, so drop the original
                (self.store.path(job_id) / job["input"]).unlink(missing_ok=True)
            log.info("done job=%s quality=%s seconds=%.1f audio_seconds=%.1f",
                     job_id, quality, time.monotonic() - started, result["duration"])
        except Shutdown:
            log.info("interrupted job=%s, will run again after restart", job_id)
            self.store.update(job_id, status="queued", stage=None, progress=0.0,
                              eta_seconds=None, attempts=job["attempts"] - 1)
        except JobGone:
            log.info("deleted while splitting job=%s", job_id)
        except Cancelled:
            self.store.keep_quick(job_id)
            log.info("improve cancelled job=%s", job_id)
        except audio.AudioError as exc:
            self._fail(job_id, str(exc))
        except MemoryError:
            self._fail(job_id, "The machine ran out of memory while splitting this track.")
        except Exception:
            if self.store.exists(job_id):
                log.exception("failed job=%s", job_id)
                self._fail(job_id, "Splitting failed. The server log has the details.")

    def _fail(self, job_id: str, message: str) -> None:
        log.warning("failed job=%s reason=%r", job_id, message)
        try:
            self.store.update(job_id, status="failed", stage=None, eta_seconds=None,
                              error=message, finished_at=time.time())
        except JobGone:
            pass

    def _checkpoint(self, job_id: str) -> None:
        """Called between pieces of work: stay alive, and stop if asked to."""
        self.store.beat()
        if self.stopping:
            raise Shutdown
        if not self.store.exists(job_id):
            raise JobGone(job_id)
        if self.store.cancel_requested(job_id):
            raise Cancelled

    def _split(self, job: dict, work: Path) -> dict:
        job_id = job["id"]
        directory = self.store.path(job_id)
        source = directory / job["input"]

        info = audio.probe(source)
        self.store.update(job_id, title=_display_name(info["tags"], job["name"]))
        frames = audio.decode(source, work / "mix.f32", self.settings.max_duration_min * 60)
        mix = audio.open_raw(work / "mix.f32", "r+")
        _sanitise(mix)
        self._checkpoint(job_id)

        # The page draws the track while it is being split. An "improve" run
        # already has the full set, which must not be replaced by this one.
        if not (directory / "peaks.json").exists():
            write_json(directory / "peaks.json", {"input": _waveform(mix, 1.0)})

        engine = self.engines.get(job["requested"])
        duration = frames / audio.SAMPLE_RATE
        self.store.update(job_id, stage="splitting", progress=_SPLIT_START, duration=duration)
        peak = self._run_engine(job_id, engine, mix, work)

        # One shared gain, only if something would clip, so the stems keep their
        # balance and still add up to the original.
        gain = min(1.0, 0.999 / peak) if peak > 0 else 1.0
        self.store.update(job_id, stage="saving", progress=_SPLIT_END, eta_seconds=None)
        result = self._save(job, info, mix, work, gain)
        result["duration"] = duration
        result["gain_db"] = round(20 * float(np.log10(gain)), 2)
        return result

    def _run_engine(self, job_id: str, engine, mix: np.ndarray, work: Path) -> float:
        """Stream the engine's output into raw files; return the loudest sample."""
        files = {name: open(work / f"{name}.f32", "wb") for name in STEMS}
        peak = 0.0
        started = time.monotonic()
        last_report = 0.0

        def sink(start: int, blocks: dict) -> None:
            nonlocal peak
            length = len(blocks["vocals"])
            blocks = dict(blocks)
            blocks["instrumental"] = mix[start : start + length] - blocks["vocals"]
            for name, block in blocks.items():
                block = np.ascontiguousarray(block, dtype=np.float32)
                peak = max(peak, float(np.abs(block).max(initial=0.0)))
                files[name].write(block.tobytes())

        def progress(fraction: float) -> None:
            nonlocal last_report
            self._checkpoint(job_id)
            now = time.monotonic()
            if now - last_report < 1.0 and fraction < 1.0:
                return
            last_report = now
            eta = None
            if fraction >= 0.02:
                eta = round((now - started) * (1 - fraction) / fraction)
            overall = _SPLIT_START + fraction * (_SPLIT_END - _SPLIT_START)
            self.store.update(job_id, progress=round(overall, 4), eta_seconds=eta)

        try:
            engine.split(mix, sink, progress)
        finally:
            for handle in files.values():
                handle.close()
        return peak

    def _save(self, job: dict, info: dict, mix: np.ndarray, work: Path, gain: float) -> dict:
        job_id = job["id"]
        directory = self.store.path(job_id)
        tags = dict(info["tags"])
        display = _display_name(tags, job["name"])
        cover = directory / job["input"] if info["cover"] else None

        stems_dir, preview_dir = work / "stems", work / "preview"
        stems_dir.mkdir()
        preview_dir.mkdir()
        peaks = {"input": _waveform(mix, gain)}
        for index, name in enumerate(STEMS):
            samples = audio.open_raw(work / f"{name}.f32")
            audio.write_master(samples, stems_dir / f"{name}.flac", gain=gain, tags=tags,
                               cover_from=cover)
            audio.write_preview(samples, preview_dir / f"{name}.mp3", gain=gain)
            peaks[name] = _waveform(samples, gain)
            self._checkpoint(job_id)
            done = (index + 1) / len(STEMS)
            self.store.update(job_id, progress=round(_SPLIT_END + done * 0.08, 4))

        analysis = {k: job.get(k) for k in ("bpm", "key", "camelot")}
        if not any(analysis.values()):
            analysis = self._analyze(mix, work)

        # Swap the new files in. On an "improve" run the quick stems stay
        # playable until this moment.
        for fresh in (stems_dir, preview_dir):
            target = directory / fresh.name
            if target.exists():
                os.rename(target, work / f"old-{fresh.name}")
            os.rename(fresh, target)
        write_json(directory / "peaks.json", peaks)
        return {"title": display, "sizes": _sizes(directory / "stems"), **analysis}

    def _analyze(self, mix: np.ndarray, work: Path) -> dict:
        try:
            drums = analyze.to_mono(audio.open_raw(work / "drums.f32"))
            bpm = analyze.tempo(drums)
            if bpm is None:
                bpm = analyze.tempo(analyze.to_mono(mix))
            harmonic = analyze.to_mono(audio.open_raw(work / "bass.f32"))
            harmonic += analyze.to_mono(audio.open_raw(work / "other.f32"))
            found = analyze.key(harmonic)
        except Exception:  # a failed estimate must not fail the split
            log.exception("tempo or key estimate failed")
            return {"bpm": None, "key": None, "camelot": None}
        name, code = found if found else (None, None)
        return {"bpm": bpm, "key": name, "camelot": code}


def _display_name(tags: dict, filename: str) -> str:
    artist, title = tags.get("artist"), tags.get("title")
    return f"{artist} - {title}" if artist and title else Path(filename).stem


def _sanitise(samples: np.ndarray, block: int = 1 << 18) -> None:
    """A crafted float WAV can hold NaN or huge values; remove them."""
    for start in range(0, len(samples), block):
        part = samples[start : start + block]
        if not np.isfinite(part).all() or np.abs(part).max(initial=0.0) > 8.0:
            samples[start : start + block] = np.clip(np.nan_to_num(part), -8.0, 8.0)


def _waveform(samples: np.ndarray, gain: float, bins: int = _BINS) -> list[float]:
    edges = np.linspace(0, len(samples), bins + 1).astype(np.int64)
    values = []
    for first, last in zip(edges[:-1], edges[1:], strict=True):
        peak = float(np.abs(samples[first:last]).max(initial=0.0))
        values.append(round(min(1.0, peak * gain), 3))
    return values


def _sizes(stems_dir: Path) -> dict:
    return {path.stem: path.stat().st_size for path in stems_dir.glob("*.flac")}


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.umask(0o077)
    worker = Worker(Settings.from_env())

    def stop(signum, _frame):
        log.info("stopping on signal %d", signum)
        worker.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    worker.run_forever()


if __name__ == "__main__":
    main()
