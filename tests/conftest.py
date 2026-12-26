from __future__ import annotations

import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.jobs import JobStore
from app.web import create_app
from app.worker import Worker

RATE = 44100
HEADERS = {"X-Requested-With": "stem-splitter"}
VISIT = "a" * 32  # the page that does the uploading, unless a test says otherwise


class FakeEngine:
    """Splits by fixed fractions, in blocks, so the pipeline can run without models."""

    shares = {"vocals": 0.4, "drums": 0.3, "bass": 0.2, "other": 0.1}

    def __init__(self, on_progress=None):
        self.on_progress = on_progress

    def split(self, mix, sink, progress):
        step = max(1, len(mix) // 4)
        for start in range(0, len(mix), step):
            block = np.array(mix[start : start + step])
            sink(start, {name: block * share for name, share in self.shares.items()})
            if self.on_progress:
                self.on_progress()
            progress(min(1.0, (start + step) / len(mix)))


class FakeEngines:
    def __init__(self):
        self.engine = FakeEngine()
        self.asked: list[str] = []

    def get(self, quality):
        self.asked.append(quality)
        return self.engine


def make_audio(path: Path, seconds: float = 2.0, *args: str) -> Path:
    """A tone written by ffmpeg, in whatever format the file name asks for."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=440:duration={seconds}", "-ac", "2", "-ar", str(RATE), *args, str(path)],
        check=True,
    )
    return path


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", models_dir=tmp_path / "models", min_free_mb=0,
                    max_upload_mb=5, max_duration_min=1, max_queue=5, threads=1)


@pytest.fixture
def store(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return JobStore(settings.data_dir)


@pytest.fixture
def engines():
    return FakeEngines()


@pytest.fixture
def worker(settings, store, engines):
    return Worker(settings, store, engines)


@pytest.fixture
def client(settings, store):
    with TestClient(create_app(settings), headers={"X-Visit": VISIT}) as test_client:
        yield test_client


@pytest.fixture
def tone(tmp_path):
    return make_audio(tmp_path / "Night Drive.wav").read_bytes()


def upload(client, data: bytes, name: str = "Night Drive.wav", quality: str = "quick",
           prefix: str = "", visit: str | None = None):
    headers = {**HEADERS, "X-File-Name": quote(name)}
    if visit:
        headers["X-Visit"] = visit
    return client.post(f"{prefix}/api/jobs", params={"quality": quality}, content=data,
                       headers=headers)


def queued_job(store: JobStore, *, requested="quick", queued_at=None, status="queued",
               attempts=0, sha="x", finished_at=None, visit=VISIT) -> dict:
    """Put a job straight into the store, without an upload."""
    job_id, staging = store.create_staging()
    now = time.time() if queued_at is None else queued_at
    (staging / "input.wav").write_bytes(b"x")
    store.see(visit)
    job = {"id": job_id, "visit": visit, "name": "a.wav", "title": "a",
           "input": "input.wav", "sha256": sha, "size": 1,
           "status": status, "stage": None, "progress": 0.0, "eta_seconds": None,
           "attempts": attempts, "requested": requested, "quality": None, "error": None,
           "created_at": now, "queued_at": now, "finished_at": finished_at}
    store.commit(staging, job)
    return job
