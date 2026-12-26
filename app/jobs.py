"""The job queue, kept as one directory per track on the data volume.

Nothing here is meant to last. In the Docker setup the volume is held in memory,
and every job belongs to the browser page that uploaded it (its "visit"): it is
wiped when that page is closed or refreshed, or has been silent for too long.

There is no database: each job is `jobs/<id>/job.json` plus its audio files.
Writes are atomic renames, so the web and worker processes can share the volume
without locks.

A job is owned by one writer at a time. The web process creates it and may
queue it again once it is at rest (retry, improve). The worker owns it while it
is processing. Deleting renames the directory away, which the worker notices.
"""

from __future__ import annotations

import contextlib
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
VISIT_ID = re.compile(r"[0-9a-f]{32}")
# A page that hasn't been heard from for this long lets others go first.
QUIET_SECONDS = 5 * 60
# However much work is left, nobody is coming back after this long.
ABANDONED_SECONDS = 6 * 3600


class JobGone(Exception):
    """The job was deleted while someone was working on it."""


class JobStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.visits = self.data_dir / "visits"
        self.visits.mkdir(exist_ok=True)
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

    # Visits: one empty file per open page, whose age says when it was last heard
    # from, and a marker once it has said goodbye.

    def see(self, visit: str) -> bool:
        """A page is uploading: start keeping track of it. False if it has left."""
        if self.has_left(visit):
            return False
        (self.visits / visit).touch()
        return True

    def heard_from(self, visit: str) -> None:
        """Note that a page is still there, if it has uploaded anything."""
        with contextlib.suppress(FileNotFoundError):
            os.utime(self.visits / visit)

    def has_left(self, visit: str) -> bool:
        return (self.visits / f"{visit}.gone").exists()

    def silent_for(self, visit: str, now: float) -> float:
        try:
            return max(0.0, now - (self.visits / visit).stat().st_mtime)
        except FileNotFoundError:
            return float("inf")

    def leave(self, visit: str) -> None:
        """Wipe everything a page uploaded. Uploads still arriving are refused."""
        if not (self.visits / visit).exists():
            return  # it never uploaded anything, so there is nothing to remember
        # The marker goes first: whoever is finishing an upload right now either
        # sees it, or has its job in the list below.
        (self.visits / f"{visit}.gone").touch()
        (self.visits / visit).unlink(missing_ok=True)
        for job in self.of_visit(visit):
            self.delete(job["id"])

    def of_visit(self, visit: str) -> list[dict]:
        return [j for j in self.all() if j["visit"] == visit]

    def has_finished_tracks(self) -> bool:
        """Is anything holding space that deleting a finished track would free?"""
        return any(j["quality"] and j["status"] in ("done", "failed") for j in self.all())

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.data_dir).free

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

        Pages that are still there go first. Then quick splits, so that a whole
        crate becomes usable soon, and the slow high-quality passes after them.
        Within a kind it is first come, first served.
        """
        now = time.time()

        def order(job: dict):
            quiet = self.silent_for(job["visit"], now) > QUIET_SECONDS
            return quiet, job["requested"] != "quick", job["queued_at"], job["id"]

        return sorted((j for j in self.all() if j["status"] == "queued"), key=order)

    def find_duplicate(self, sha256: str, visit: str) -> dict | None:
        return next((j for j in self.of_visit(visit) if j["sha256"] == sha256), None)

    def delete(self, job_id: str) -> bool:
        trash = self.root / f".trash-{secrets.token_hex(8)}"
        try:
            os.rename(self.path(job_id), trash)
        except (KeyError, FileNotFoundError):
            return False
        shutil.rmtree(trash, ignore_errors=True)
        return True

    def sweep(self, idle_seconds: float, now: float | None = None) -> list[str]:
        """Wipe the tracks of pages that have vanished, and abandoned leftovers.

        A locked phone goes silent without having left, so the clock starts from
        the later of its last word and the end of its last split, and doesn't run
        while there is still work to do (up to a few hours).
        """
        now = time.time() if now is None else now
        removed = []
        pages: dict[str, list[dict]] = {}
        for job in self.all():
            pages.setdefault(job["visit"], []).append(job)
        for visit, jobs in pages.items():
            silent = self.silent_for(visit, now)
            busy = any(j["status"] in ("queued", "processing") for j in jobs)
            finished = max((j["finished_at"] or 0 for j in jobs), default=0)
            waited = min(silent, now - finished)
            if (self.has_left(visit) or silent >= ABANDONED_SECONDS
                    or (not busy and waited >= idle_seconds)):
                removed += [j["id"] for j in jobs if self.delete(j["id"])]
                (self.visits / visit).unlink(missing_ok=True)
        for marker in self.visits.iterdir():
            keep = ABANDONED_SECONDS if marker.suffix == ".gone" else idle_seconds
            if marker.name not in pages and _older(marker, keep, now):
                marker.unlink(missing_ok=True)
        for entry in self.root.iterdir():
            if entry.name.startswith(".trash-") or (
                    entry.name.startswith(".staging-") and _older(entry, 6 * 3600, now)):
                shutil.rmtree(entry, ignore_errors=True)
        # Converted downloads are removed once sent; this catches interrupted ones.
        for entry in (self.data_dir / "exports").glob("*"):
            if _older(entry, 3600, now):
                entry.unlink(missing_ok=True)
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


def _older(path: Path, seconds: float, now: float) -> bool:
    try:
        return now - path.stat().st_mtime > seconds
    except FileNotFoundError:
        return False
