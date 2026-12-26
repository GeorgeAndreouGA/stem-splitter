"""The job queue, kept as one directory per track on the data volume.

There is no database: each job is `jobs/<id>/job.json` plus its audio files.
Writes are atomic renames, so the web and worker processes can share the volume
without locks, and the queue survives restarts.

A job is owned by one writer at a time. The web process creates it and may
queue it again once it is at rest (retry, improve). The worker owns it while it
is processing. Deleting renames the directory away, which the worker notices.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

STEMS = ("vocals", "drums", "bass", "other", "instrumental")
QUALITIES = ("quick", "best")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_CANCEL = "cancel-improve"


class JobGone(Exception):
    """The job was deleted while someone was working on it."""


class JobStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.heartbeat_path = self.data_dir / "worker.heartbeat"

    def path(self, job_id: str) -> Path:
        if not _JOB_ID.fullmatch(job_id):
            raise KeyError(job_id)
        return self.root / job_id

    def get(self, job_id: str) -> dict | None:
        try:
            return json.loads((self.path(job_id) / "job.json").read_text("utf-8"))
        except (KeyError, OSError, ValueError):
            return None

    def save(self, job: dict) -> None:
        directory = self.path(job["id"])
        try:
            write_json(directory / "job.json", job)
        except FileNotFoundError as exc:
            raise JobGone(job["id"]) from exc

    def update(self, job_id: str, **changes) -> dict:
        job = self.get(job_id)
        if job is None:
            raise JobGone(job_id)
        job.update(changes)
        self.save(job)
        return job

    def exists(self, job_id: str) -> bool:
        return (self.path(job_id) / "job.json").is_file()

    # Stopping an "improve". A running job belongs to the worker, so the web
    # process leaves a note that the worker reads between pieces of audio.

    def request_cancel(self, job_id: str) -> None:
        try:
            (self.path(job_id) / _CANCEL).touch()
        except FileNotFoundError as exc:
            raise JobGone(job_id) from exc

    def cancel_requested(self, job_id: str) -> bool:
        return (self.path(job_id) / _CANCEL).is_file()

    def clear_cancel(self, job_id: str) -> None:
        (self.path(job_id) / _CANCEL).unlink(missing_ok=True)

    def keep_quick(self, job_id: str) -> dict:
        """Put a track back to rest with the quick stems it already has."""
        return self.update(job_id, status="done", requested="quick", stage=None, progress=1.0,
                           eta_seconds=None, error=None, finished_at=time.time())

    # Creation: fill a hidden staging directory, then rename it into place, so
    # the worker never sees a half-uploaded track.

    def create_staging(self) -> tuple[str, Path]:
        job_id = secrets.token_hex(16)
        staging = self.root / f".staging-{job_id}"
        staging.mkdir(mode=0o700)
        return job_id, staging

    def commit(self, staging: Path, job: dict) -> None:
        write_json(staging / "job.json", job)
        os.rename(staging, self.path(job["id"]))

    def all(self) -> list[dict]:
        jobs = [self.get(p.name) for p in self.root.iterdir() if _JOB_ID.fullmatch(p.name)]
        return sorted((j for j in jobs if j), key=lambda j: (j["created_at"], j["id"]))

    def queue(self) -> list[dict]:
        """Waiting jobs in the order they will run.

        Quick splits go first so that a whole crate becomes usable soon; the slow
        high-quality passes follow. Within a kind it is first come, first served.
        """
        waiting = [j for j in self.all() if j["status"] == "queued"]
        return sorted(waiting, key=lambda j: (j["requested"] != "quick", j["queued_at"], j["id"]))

    def find_duplicate(self, sha256: str) -> dict | None:
        return next((j for j in self.all() if j["sha256"] == sha256), None)

    def delete(self, job_id: str) -> bool:
        trash = self.root / f".trash-{secrets.token_hex(8)}"
        try:
            os.rename(self.path(job_id), trash)
        except (KeyError, FileNotFoundError):
            return False
        shutil.rmtree(trash, ignore_errors=True)
        return True

    def sweep(self, retention_seconds: float, now: float | None = None) -> list[str]:
        """Delete finished jobs past their keep time, and abandoned leftovers."""
        now = time.time() if now is None else now
        removed = []
        for job in self.all():
            if job["status"] in ("done", "failed"):
                if now - job["finished_at"] >= retention_seconds and self.delete(job["id"]):
                    removed.append(job["id"])
        for entry in self.root.iterdir():
            if entry.name.startswith((".trash-", ".staging-")):
                try:
                    stale = now - entry.stat().st_mtime > 6 * 3600
                except FileNotFoundError:
                    continue
                if stale or entry.name.startswith(".trash-"):
                    shutil.rmtree(entry, ignore_errors=True)
        # Converted downloads are removed once sent; this catches interrupted ones.
        for entry in (self.data_dir / "exports").glob("*"):
            try:
                if now - entry.stat().st_mtime > 3600:
                    entry.unlink()
            except FileNotFoundError:
                pass
        return removed

    def recover_interrupted(self, max_attempts: int = 2) -> None:
        """Run at worker start: requeue what was running when it stopped.

        A job that has already taken the worker down twice is marked failed
        instead, so one bad file cannot loop forever.
        """
        for job in self.all():
            if job["status"] != "processing":
                continue
            if job["attempts"] >= max_attempts:
                job.update(
                    status="failed",
                    error="Splitting stopped twice on this track, usually because the "
                    "machine ran out of memory.",
                    finished_at=time.time(),
                )
            else:
                job.update(status="queued")
            job.update(progress=0.0, stage=None, eta_seconds=None)
            self.save(job)

    def beat(self) -> None:
        self.heartbeat_path.touch()

    def heartbeat_age(self) -> float | None:
        try:
            return max(0.0, time.time() - self.heartbeat_path.stat().st_mtime)
        except FileNotFoundError:
            return None


def write_json(path: Path, data) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(temporary, path)
