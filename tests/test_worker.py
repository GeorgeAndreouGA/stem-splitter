import json
import subprocess

import numpy as np
import pytest

from app import audio
from tests.conftest import RATE, make_audio, upload


def samples(path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32).reshape(-1, 2)


def tags(path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags:stream=codec_type", "-of", "json",
         str(path)], capture_output=True, check=True).stdout
    info = json.loads(out)
    found = {k.lower(): v for k, v in info["format"].get("tags", {}).items()}
    found["streams"] = [s["codec_type"] for s in info["streams"]]
    return found


def test_split_keeps_alignment_tags_artwork_and_cleans_up(client, store, worker, tmp_path):
    cover = tmp_path / "cover.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64",
                    "-frames:v", "1", str(cover)], check=True)
    track = tmp_path / "in.mp3"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-i", str(cover), "-map", "0:a", "-map", "1:v", "-ac", "2", "-ar", str(RATE),
         "-c:v", "copy", "-disposition:v", "attached_pic",
         "-metadata", "artist=DJ Test", "-metadata", "title=Night Drive", str(track)], check=True)

    job_id = upload(client, track.read_bytes(), "in.mp3").json()["job"]["id"]
    assert worker.run_once()

    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "done", job["error"]
    assert job["title"] == "DJ Test - Night Drive"
    assert job["quality"] == "quick" and job["can_improve"]
    directory = store.path(job_id)
    original = samples(track)
    stems = {n: samples(directory / "stems" / f"{n}.flac")
             for n in ("vocals", "drums", "bass", "other", "instrumental")}
    assert {len(s) for s in stems.values()} == {len(original)}
    np.testing.assert_allclose(
        sum(stems[n] for n in ("vocals", "drums", "bass", "other")), original, atol=1e-5)
    np.testing.assert_allclose(stems["instrumental"], original - stems["vocals"], atol=1e-5)

    vocals_tags = tags(directory / "stems" / "vocals.flac")
    assert vocals_tags["artist"] == "DJ Test"
    assert "video" in vocals_tags["streams"], "artwork should be carried over"
    peaks = client.get(f"/api/jobs/{job_id}/peaks").json()
    assert set(peaks) == {"input", "vocals", "drums", "bass", "other", "instrumental"}
    assert not (directory / "work").exists()


def test_improve_reuses_the_upload_then_drops_it(client, store, worker, engines, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    worker.run_once()
    assert (store.path(job_id) / "input.wav").exists()

    improved = client.post(f"/api/jobs/{job_id}/improve",
                           headers={"X-Requested-With": "stem-splitter"}).json()
    assert improved["status"] == "queued"
    assert improved["quality"] == "quick" and improved["stems"], "quick stems stay playable"
    worker.run_once()

    job = client.get(f"/api/jobs/{job_id}").json()
    assert (job["status"], job["quality"], job["can_improve"]) == ("done", "best", False)
    assert engines.asked == ["quick", "best"]
    assert not (store.path(job_id) / "input.wav").exists()


def test_clipping_is_avoided_with_one_gain_for_all_stems(client, store, worker, tmp_path):
    loud = tmp_path / "loud.wav"
    np.full((RATE, 2), 2.0, np.float32).tofile(tmp_path / "loud.raw")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i",
                    str(tmp_path / "loud.raw"), "-c:a", "pcm_f32le", str(loud)], check=True)
    job_id = upload(client, loud.read_bytes(), "loud.wav").json()["job"]["id"]
    worker.run_once()
    job = store.get(job_id)
    stems = store.path(job_id) / "stems"
    assert job["gain_db"] < 0
    # A 2.0 input gives 0.8 vocals and a 1.2 instrumental, the loudest output.
    assert samples(stems / "instrumental.flac").max() == pytest.approx(0.999, rel=1e-3)
    assert samples(stems / "vocals.flac").max() == pytest.approx(0.8 * 0.999 / 1.2, rel=1e-3)


def test_unreadable_file_fails_with_a_plain_message_and_can_be_retried(client, worker):
    job_id = upload(client, b"definitely not audio" * 100, "broken.mp3").json()["job"]["id"]
    worker.run_once()
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert "audio" in job["error"]
    assert job["can_retry"]
    again = client.post(f"/api/jobs/{job_id}/retry",
                        headers={"X-Requested-With": "stem-splitter"})
    assert again.json()["status"] == "queued"


def test_playlist_cannot_make_ffmpeg_read_local_files(client, store, worker, tmp_path):
    secret = make_audio(tmp_path / "secret.wav")
    playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:2,\n{secret}\n#EXT-X-ENDLIST\n"
    job_id = upload(client, playlist.encode(), "trap.mp3").json()["job"]["id"]
    worker.run_once()
    assert store.get(job_id)["status"] == "failed"
    assert not (store.path(job_id) / "stems").exists()


def test_tracks_over_the_length_limit_are_refused(client, store, worker, tmp_path):
    long_track = make_audio(tmp_path / "long.mp3", 62.0)
    job_id = upload(client, long_track.read_bytes(), "long.mp3").json()["job"]["id"]
    worker.run_once()
    assert "longer than the 1 minute limit" in store.get(job_id)["error"]


def test_deleting_a_track_while_it_splits_stops_the_work(client, store, worker, engines, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    engines.engine.on_progress = lambda: store.delete(job_id)
    worker.run_once()
    assert store.all() == []
    assert not store.path(job_id).exists()


def test_stopping_the_worker_puts_the_track_back_in_line(client, store, worker, engines, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    engines.engine.on_progress = lambda: setattr(worker, "stopping", True)
    worker.run_once()
    job = store.get(job_id)
    assert (job["status"], job["attempts"]) == ("queued", 0)


def test_non_finite_input_samples_are_removed(client, store, worker, tmp_path):
    raw = np.full((RATE, 2), 0.1, np.float32)
    raw[100:200] = np.nan
    raw[300:400] = np.inf
    raw.tofile(tmp_path / "nan.raw")
    wav = tmp_path / "nan.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i",
                    str(tmp_path / "nan.raw"), "-c:a", "pcm_f32le", str(wav)], check=True)
    job_id = upload(client, wav.read_bytes(), "nan.wav").json()["job"]["id"]
    worker.run_once()
    assert store.get(job_id)["status"] == "done"
    assert np.isfinite(samples(store.path(job_id) / "stems" / "other.flac")).all()


def test_export_mixes_selected_stems(client, store, worker, tmp_path):
    # Long enough for many blocks, so a stem going missing part-way would show.
    track = make_audio(tmp_path / "long.wav", 25.0).read_bytes()
    job_id = upload(client, track, "long.wav").json()["job"]["id"]
    worker.run_once()
    stems = store.path(job_id) / "stems"
    names = ("vocals", "drums", "bass", "other")
    target = tmp_path / "mix.wav"
    audio.export([stems / f"{n}.flac" for n in names], target, "wav", "mix")
    expected = sum(samples(stems / f"{n}.flac") for n in names)
    assert len(samples(target)) == len(expected)
    np.testing.assert_allclose(samples(target), expected, atol=1e-5)


def test_mixed_download_keeps_tags_and_artwork(client, store, worker, tmp_path):
    cover = tmp_path / "cover.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64",
                    "-frames:v", "1", str(cover)], check=True)
    track = tmp_path / "in.mp3"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-i", str(cover),
         "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic",
         "-metadata", "artist=DJ Test", "-metadata", "title=Night Drive", str(track)], check=True)
    job_id = upload(client, track.read_bytes(), "in.mp3").json()["job"]["id"]
    worker.run_once()
    stems = store.path(job_id) / "stems"
    target = tmp_path / "mix.mp3"
    audio.export([stems / "drums.flac", stems / "bass.flac"], target, "mp3", "Mix title")
    found = tags(target)
    assert (found["artist"], found["title"]) == ("DJ Test", "Mix title")
    assert "video" in found["streams"]


HEADERS = {"X-Requested-With": "stem-splitter"}


def post(client, job_id, action):
    return client.post(f"/api/jobs/{job_id}/{action}", headers=HEADERS)


def quick_split(client, worker, tone) -> str:
    job_id = upload(client, tone).json()["job"]["id"]
    worker.run_once()
    return job_id


def test_title_and_waveform_are_there_while_the_track_is_split(client, worker, engines, tmp_path):
    track = make_audio(tmp_path / "in.mp3", 2.0, "-metadata", "artist=DJ Test",
                       "-metadata", "title=Night Drive")
    job_id = upload(client, track.read_bytes(), "in.mp3").json()["job"]["id"]
    assert client.get(f"/api/jobs/{job_id}/peaks").status_code == 409
    seen = {}

    def look():
        seen["peaks"] = client.get(f"/api/jobs/{job_id}/peaks").json()
        seen["title"] = client.get(f"/api/jobs/{job_id}").json()["title"]

    engines.engine.on_progress = look
    worker.run_once()
    assert seen["title"] == "DJ Test - Night Drive"
    assert list(seen["peaks"]) == ["input"] and len(seen["peaks"]["input"]) == 800


def test_cancelling_a_waiting_improve_keeps_the_quick_stems(client, worker, engines, tone):
    job_id = quick_split(client, worker, tone)
    assert post(client, job_id, "improve").json()["can_cancel"]

    job = post(client, job_id, "cancel").json()
    assert (job["status"], job["quality"], job["can_improve"]) == ("done", "quick", True)
    assert job["stems"] and not job["can_cancel"]
    assert not worker.run_once()
    assert engines.asked == ["quick"]


def test_cancelling_a_running_improve_keeps_the_quick_stems(client, store, worker, engines, tone):
    job_id = quick_split(client, worker, tone)
    before = client.get(f"/api/jobs/{job_id}/peaks").json()
    post(client, job_id, "improve")
    engines.engine.on_progress = lambda: post(client, job_id, "cancel")
    worker.run_once()

    job = client.get(f"/api/jobs/{job_id}").json()
    assert (job["status"], job["quality"], job["error"]) == ("done", "quick", None)
    assert client.get(f"/api/jobs/{job_id}/peaks").json() == before
    assert not (store.path(job_id) / "work").exists()

    # Asking again afterwards works: the earlier cancel is forgotten.
    engines.engine.on_progress = None
    post(client, job_id, "improve")
    worker.run_once()
    assert client.get(f"/api/jobs/{job_id}").json()["quality"] == "best"


def test_only_an_improve_can_be_cancelled(client, worker, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    assert post(client, job_id, "cancel").status_code == 409  # first split: delete instead
    worker.run_once()
    assert post(client, job_id, "cancel").status_code == 409  # nothing running
