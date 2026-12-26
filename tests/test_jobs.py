import os
import time

import pytest

from app.jobs import JobGone
from tests.conftest import queued_job


def test_quick_jobs_run_before_best_and_otherwise_in_arrival_order(store):
    slow = queued_job(store, requested="best", queued_at=1)
    second = queued_job(store, queued_at=3)
    first = queued_job(store, queued_at=2)
    assert [j["id"] for j in store.queue()] == [first["id"], second["id"], slow["id"]]


@pytest.mark.parametrize("bad", ["", "..", "../etc", "a" * 31, "g" * 32, "A" * 32])
def test_only_real_job_ids_reach_the_filesystem(store, bad):
    with pytest.raises(KeyError):
        store.path(bad)
    assert store.get(bad) is None
    assert store.delete(bad) is False


def test_saving_a_deleted_job_reports_it_gone(store):
    job = queued_job(store)
    assert store.delete(job["id"])
    with pytest.raises(JobGone):
        store.save(job)
    assert store.all() == []


def test_sweep_removes_old_finished_jobs_but_never_waiting_ones(store):
    now = time.time()
    old = queued_job(store, status="done", finished_at=now - 100)
    fresh = queued_job(store, status="done", finished_at=now - 10)
    waiting = queued_job(store, queued_at=now - 10_000)
    abandoned = store.root / ".staging-leftover"
    abandoned.mkdir()
    os.utime(abandoned, (now - 90_000, now - 90_000))
    (store.data_dir / "exports").mkdir()
    stale_export = store.data_dir / "exports" / "old.wav"
    stale_export.write_bytes(b"x")
    os.utime(stale_export, (now - 7200, now - 7200))

    assert store.sweep(retention_seconds=50, now=now) == [old["id"]]
    assert {j["id"] for j in store.all()} == {fresh["id"], waiting["id"]}
    assert not abandoned.exists()
    assert not stale_export.exists()


def test_interrupted_jobs_are_requeued_once_then_failed(store):
    once = queued_job(store, status="processing", attempts=1)
    twice = queued_job(store, status="processing", attempts=2)
    store.recover_interrupted()
    assert store.get(once["id"])["status"] == "queued"
    assert store.get(twice["id"])["status"] == "failed"
    assert "memory" in store.get(twice["id"])["error"]
