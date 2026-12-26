"""Only music gets in, and the server holds it just as long as the page is there."""

import logging
import subprocess
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from app import audio
from app.web import create_app
from app.worker import Worker
from tests.conftest import HEADERS, RATE, VISIT, make_audio, upload

OTHER = "b" * 32


def video(path, *args):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=5",
         "-f", "lavfi", "-i", "sine=duration=1", *args, "-shortest", str(path)], check=True)
    return path.read_bytes()


def goodbye(client, visit=VISIT, **headers):
    return client.post("/api/goodbye", content=visit, headers=headers)


def files(settings):
    """Every file the server is holding about anybody's track."""
    return sorted(p.name for p in (settings.data_dir / "jobs").rglob("*") if p.is_file())


def listed(client, visit=VISIT):
    return client.get("/api/jobs", headers={"X-Visit": visit}).json()["jobs"]


# -- only music ---------------------------------------------------------------

def test_video_formats_are_not_offered(client):
    offered = client.get("/api/config").json()["upload_extensions"]
    assert ".m4a" in offered and ".mp4" not in offered and ".webm" not in offered


@pytest.mark.parametrize("suffix", [".mp4", ".webm"])
def test_a_video_renamed_to_music_is_refused_and_deleted(client, store, worker, tmp_path, suffix):
    data = video(tmp_path / f"clip{suffix}")
    name = "clip.m4a" if suffix == ".mp4" else "clip.ogg"
    job_id = upload(client, data, name).json()["job"]["id"]
    worker.run_once()
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed" and not job["can_retry"]
    assert "video" in job["error"] or "audio file" in job["error"]
    assert [p.name for p in store.path(job_id).iterdir()] == ["job.json"]


def test_artwork_in_an_m4a_is_not_taken_for_video(client, worker, tmp_path):
    cover = tmp_path / "cover.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64",
                    "-frames:v", "1", str(cover)], check=True)
    track = tmp_path / "in.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-i", str(cover),
         "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic",
         str(track)], check=True)
    job_id = upload(client, track.read_bytes(), "in.m4a").json()["job"]["id"]
    worker.run_once()
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "done"


def test_junk_is_thrown_out_while_another_track_is_still_splitting(client, store, worker, engines,
                                                                   tone):
    upload(client, tone)
    seen = {}

    def add_junk_then_look():
        if "id" not in seen:
            seen["id"] = upload(client, b"not music" * 50, "junk.mp3").json()["job"]["id"]
        elif "status" not in seen:
            seen["status"] = store.get(seen["id"])["status"]
            seen["kept"] = (store.path(seen["id"]) / "input.mp3").exists()

    engines.engine.on_progress = add_junk_then_look
    worker.run_once()
    assert (seen["status"], seen["kept"]) == ("failed", False)


def test_adding_a_rejected_file_again_does_not_bring_it_back(client, settings, worker):
    junk = b"not music" * 50
    job_id = upload(client, junk, "junk.mp3").json()["job"]["id"]
    worker.run_once()
    again = upload(client, junk, "junk.mp3").json()
    assert again["duplicate"] and again["job"]["id"] == job_id
    assert again["job"]["status"] == "failed"
    assert files(settings) == ["job.json"]


def test_an_unexpected_error_does_not_stop_the_worker(worker, monkeypatch, caplog):
    def explode():
        worker.stopping = True
        raise OSError(28, "No space left on device", "/data/jobs/Secret Name")

    monkeypatch.setattr(worker, "run_once", explode)
    worker.run_forever()
    assert "No space left" in caplog.text and "Secret" not in caplog.text


# -- each page has its own tracks ---------------------------------------------

def test_a_page_sees_only_its_own_tracks(client, tone):
    mine = upload(client, tone).json()["job"]["id"]
    assert [j["id"] for j in listed(client)] == [mine]
    assert listed(client, OTHER) == []

    theirs = upload(client, tone, visit=OTHER).json()
    assert not theirs["duplicate"] and theirs["job"]["id"] != mine


@pytest.mark.parametrize("visit", ["", "abc", "A" * 32, "../../etc", "g" * 32])
def test_listing_and_uploading_need_a_proper_page_id(client, settings, visit):
    assert client.get("/api/jobs", headers={"X-Visit": visit}).status_code == 400
    headers = {**HEADERS, "X-Visit": visit, "X-File-Name": "a.wav"}
    assert client.post("/api/jobs", content=b"abc", headers=headers).status_code == 400
    assert files(settings) == []


def test_the_file_name_travels_in_a_header_not_the_address(client):
    job = upload(client, b"x" * 10, "Beyoncé - Halo (100% edit).wav").json()["job"]
    assert job["title"] == "Beyoncé - Halo (100% edit)"
    response = client.post("/api/jobs?filename=a.wav", content=b"abc", headers=HEADERS)
    assert response.status_code == 415


# -- wiped when the page goes -------------------------------------------------

def test_leaving_the_page_wipes_its_tracks_and_nobody_elses(client, settings, worker, tone):
    upload(client, tone)
    worker.run_once()
    upload(client, tone, visit=OTHER)
    assert goodbye(client).status_code == 204
    assert listed(client) == []
    assert files(settings) == ["input.wav", "job.json"]
    assert len(listed(client, OTHER)) == 1


def test_leaving_stops_a_split_that_is_running(client, settings, worker, engines, tone):
    upload(client, tone)
    engines.engine.on_progress = lambda: goodbye(client)
    worker.run_once()
    assert files(settings) == []


def test_an_upload_that_arrives_after_goodbye_is_thrown_away(client, settings, tone):
    upload(client, tone)
    assert goodbye(client).status_code == 204
    assert upload(client, tone).status_code == 410
    assert listed(client) == []
    assert files(settings) == []


def test_pages_that_never_uploaded_leave_no_trace(client, settings):
    listed(client, OTHER)
    goodbye(client, "c" * 32)
    assert list((settings.data_dir / "visits").iterdir()) == []


def test_goodbye_while_the_file_is_still_coming_in(client, settings, store):
    def chunks():
        yield b"0" * 1000
        store.leave(VISIT)  # what goodbye does; the test client can't nest requests
        yield b"0" * 1000

    assert upload(client, chunks()).status_code == 410
    assert files(settings) == []


def test_other_websites_cannot_say_goodbye_for_you(client, tone):
    upload(client, tone)
    assert goodbye(client, **{"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert len(listed(client)) == 1


def test_goodbye_needs_the_password_when_there_is_one(settings, store):
    app = create_app(replace(settings, password="correct horse"))
    with TestClient(app) as client:
        assert goodbye(client).status_code == 401


# -- logs ---------------------------------------------------------------------

def test_errors_are_logged_without_names_from_the_track(client, worker, engines, tmp_path, caplog,
                                                        monkeypatch):
    caplog.set_level(logging.DEBUG)
    track = make_audio(tmp_path / "in.mp3", 1.0, "-metadata", "title=Secret Title")
    good = upload(client, track.read_bytes(), "Secret File.mp3").json()["job"]["id"]
    worker.run_once()

    def crash(sources, target, fmt, title):
        raise subprocess.CalledProcessError(1, ["ffmpeg", "-metadata", f"title={title}"])

    monkeypatch.setattr(audio, "export", crash)
    response = client.get(f"/api/jobs/{good}/download?stems=vocals")
    assert response.status_code == 500 and response.json()["error"]

    def explode():
        raise RuntimeError("could not handle Secret Title")

    upload(client, make_audio(tmp_path / "b.wav", 1.5).read_bytes(), "Secret Two.wav")
    engines.engine.on_progress = explode
    worker.run_once()

    assert "CalledProcessError" in caplog.text and "RuntimeError" in caplog.text
    assert "Secret" not in caplog.text


# -- temporary space ----------------------------------------------------------

def test_tracks_wait_for_room_instead_of_failing(client, settings, store, engines, tone):
    roomy = Worker(settings, store, engines)
    upload(client, tone)
    roomy.run_once()
    second = upload(client, make_audio(settings.data_dir / "b.wav", 1.0).read_bytes(), "b.wav")
    second = second.json()["job"]["id"]

    full = replace(settings, min_free_mb=10**9)
    assert not Worker(full, store, engines).run_once()
    with TestClient(create_app(full), headers={"X-Visit": VISIT}) as cramped:
        assert cramped.get(f"/api/jobs/{second}").json()["waiting_for_space"]
    assert store.get(second)["status"] == "queued"
    assert roomy.run_once()
    assert store.get(second)["status"] == "done"


def test_with_nothing_to_delete_a_track_runs_anyway(client, settings, store, engines, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    assert Worker(replace(settings, min_free_mb=10**9), store, engines).run_once()
    assert store.get(job_id)["status"] == "done"


def test_a_rejected_file_does_not_hold_the_queue(client, settings, store, engines, tone):
    upload(client, b"not music" * 50, "junk.mp3")
    job_id = upload(client, tone).json()["job"]["id"]
    cramped = Worker(replace(settings, min_free_mb=10**9), store, engines)
    assert cramped.run_once()
    assert store.get(job_id)["status"] == "done"


def test_running_out_of_room_keeps_the_upload_for_another_try(client, store, worker, tone,
                                                              monkeypatch):
    job_id = upload(client, tone).json()["job"]["id"]
    monkeypatch.setattr(store, "free_bytes", lambda: RATE)
    worker.run_once()
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed" and "space" in job["error"] and job["can_retry"]
