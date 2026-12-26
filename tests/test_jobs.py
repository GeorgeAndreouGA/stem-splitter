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


def seen(store, visit, ago, now):
    """Pretend the page was last heard from this many seconds ago."""
    os.utime(store.data_dir / "visits" / visit, (now - ago, now - ago))


@pytest.mark.parametrize("silent_for, status, finished_ago, wiped", [
    (100, "done", 100, True),       # the browser is gone and the work is long done
    (10, "done", 100, False),       # the page is still there
    (100, "done", 10, False),       # it finished while the phone was locked
    (100, "failed", 100, True),
    (100, "queued", None, False),   # still working
    (100, "processing", None, False),
    (30_000, "queued", None, True),  # hours of silence: stop working for nobody
])
def test_a_page_that_vanishes_has_its_tracks_wiped(store, silent_for, status, finished_ago,
                                                   wiped):
    now = time.time()
    job = queued_job(store, status=status,
                     finished_at=None if finished_ago is None else now - finished_ago)
    seen(store, job["visit"], silent_for, now)
    assert (store.sweep(idle_seconds=50, now=now) == [job["id"]]) is wiped
    assert (store.get(job["id"]) is None) is wiped


def test_sweep_clears_leftovers(store):
    now = time.time()
    abandoned = store.root / ".staging-leftover"
    abandoned.mkdir()
    os.utime(abandoned, (now - 90_000, now - 90_000))
    (store.data_dir / "exports").mkdir()
    stale_export = store.data_dir / "exports" / "old.wav"
    stale_export.write_bytes(b"x")
    os.utime(stale_export, (now - 7200, now - 7200))

    store.sweep(idle_seconds=50, now=now)
    assert not abandoned.exists()
    assert not stale_export.exists()


def test_tracks_of_a_silent_page_wait_behind_the_others(store):
    now = time.time()
    gone_quiet = queued_job(store, queued_at=1, visit="b" * 32)
    seen(store, "b" * 32, 600, now)
    present = queued_job(store, queued_at=2)
    assert [j["id"] for j in store.queue()] == [present["id"], gone_quiet["id"]]


def test_interrupted_jobs_are_requeued_once_then_failed(store):
    once = queued_job(store, status="processing", attempts=1)
    twice = queued_job(store, status="processing", attempts=2)
    store.recover_interrupted()
    assert store.get(once["id"])["status"] == "queued"
    assert store.get(twice["id"])["status"] == "failed"
    assert "memory" in store.get(twice["id"])["error"]
