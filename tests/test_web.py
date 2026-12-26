import io
import re
import zipfile
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from app.web import clean_name, create_app, download_name
from tests.conftest import HEADERS, VISIT, upload


def test_upload_queues_the_track_and_reports_its_place(client, tone):
    response = upload(client, tone)
    assert response.status_code == 201
    job = response.json()["job"]
    assert (job["status"], job["queue_position"], job["title"]) == ("queued", 1, "Night Drive")
    assert [j["id"] for j in client.get("/api/jobs").json()["jobs"]] == [job["id"]]


def test_the_same_file_twice_is_not_split_twice(client, store, tone):
    first = upload(client, tone).json()
    second = upload(client, tone, "copy.wav").json()
    assert second["duplicate"] and second["job"]["id"] == first["job"]["id"]
    assert len(store.all()) == 1


@pytest.mark.parametrize("name, data, status", ids=str.split(
    "text mp4 webm script noname empty toobig"), argvalues=[
    ("notes.txt", b"hello", 415),
    ("clip.mp4", b"abc", 415),
    ("clip.webm", b"abc", 415),
    ("run.sh", b"#!/bin/sh", 415),
    ("", b"abc", 415),
    ("empty.wav", b"", 400),
    ("big.wav", b"0" * (5 * 1024 * 1024 + 1), 413),
])
def test_bad_uploads_are_refused_and_leave_nothing_behind(client, store, name, data, status):
    assert upload(client, data, name).status_code == status
    assert list(store.root.iterdir()) == []


def test_upload_without_a_declared_length_is_still_limited(client, store):
    def chunks():
        for _ in range(6):
            yield b"0" * 1024 * 1024

    assert upload(client, chunks(), "big.wav").status_code == 413
    assert list(store.root.iterdir()) == []


def test_queue_has_a_limit(client):
    for i in range(5):
        assert upload(client, bytes([i + 1]) * 10, f"{i}.wav").status_code == 201
    assert upload(client, b"z" * 10, "one-too-many.wav").status_code == 429


def test_low_disk_space_refuses_uploads(settings, store, tone):
    app = create_app(replace(settings, min_free_mb=10**9))
    with TestClient(app, headers={"X-Visit": VISIT}) as client:
        assert upload(client, tone).status_code == 507


@pytest.mark.parametrize("headers", [
    {},
    {**HEADERS, "Sec-Fetch-Site": "cross-site"},
    {**HEADERS, "Sec-Fetch-Site": "same-site"},
])
def test_other_websites_cannot_change_anything(client, store, headers):
    response = client.post("/api/jobs?filename=a.wav", content=b"abc", headers=headers)
    assert response.status_code == 403
    assert store.all() == []


def test_security_headers_are_on_pages_api_and_errors(client):
    for path in ("/", "/api/config", "/api/jobs/" + "0" * 32, "/static/app.js", "/nope"):
        headers = client.get(path).headers
        assert "default-src 'none'" in headers["content-security-policy"], path
        assert headers["x-content-type-options"] == "nosniff", path
        assert headers["x-frame-options"] == "DENY", path
    assert client.get("/api/config").headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", [
    "/static/../web.py", "/static/%2e%2e/web.py", "/static/..%2f..%2fweb.py",
    "/api/jobs/..%2f..%2fsecret", "/api/jobs/%2e%2e",
])
def test_path_traversal_finds_nothing(client, path):
    response = client.get(path)
    assert response.status_code == 404
    assert "create_app" not in response.text


def test_unknown_stems_and_formats_are_refused(client, worker, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    assert client.get(f"/api/jobs/{job_id}/download?stems=vocals").status_code == 409
    worker.run_once()
    for query in ("stems=../../x", "stems=vocals,vocals", "stems=", "stems=vocals&format=exe"):
        assert client.get(f"/api/jobs/{job_id}/download?{query}").status_code == 400, query
    assert client.get(f"/api/jobs/{job_id}/preview/nope").status_code == 404


def test_download_one_stem_a_mix_and_a_zip(client, settings, worker, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    worker.run_once()
    url = f"/api/jobs/{job_id}"

    one = client.get(f"{url}/download?stems=vocals&format=wav")
    assert one.content[:4] == b"RIFF"
    assert "Night%20Drive%20%28Vocals%29.wav" in one.headers["content-disposition"]
    mix = client.get(f"{url}/download?stems=drums,bass,other&format=mp3")
    assert "%28Instrumental%29.mp3" in mix.headers["content-disposition"]

    archive = zipfile.ZipFile(io.BytesIO(client.get(f"{url}/zip?format=aiff").content))
    assert archive.testzip() is None
    assert sorted(archive.namelist()) == [
        f"Night Drive ({n}).aiff" for n in ("Bass", "Drums", "Instrumental", "Other", "Vocals")]
    assert list((settings.data_dir / "exports").iterdir()) == [], "temporary files are removed"


def test_downloads_at_the_same_time_are_converted_one_by_one(client, worker, tone, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from app import audio

    job_id = upload(client, tone).json()["job"]["id"]
    worker.run_once()
    running, most, lock, real = 0, 0, threading.Lock(), audio.export

    def watched(*args):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        try:
            time.sleep(0.05)
            real(*args)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(audio, "export", watched)
    url = f"/api/jobs/{job_id}"
    paths = [f"{url}/download?stems=vocals,drums", f"{url}/zip?format=mp3",
             f"{url}/download?stems=bass&format=aiff"]
    with ThreadPoolExecutor(3) as pool:
        codes = [r.status_code for r in pool.map(client.get, paths)]
    assert codes == [200, 200, 200]
    assert most == 1


def test_delete(client, store, tone):
    job_id = upload(client, tone).json()["job"]["id"]
    assert client.delete(f"/api/jobs/{job_id}", headers=HEADERS).status_code == 204
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    assert store.all() == []


# -- subpath ------------------------------------------------------------------

@pytest.fixture
def subpath_client(settings, store):
    app = create_app(replace(settings, base_path="/example"))
    with TestClient(app, headers={"X-Visit": VISIT}) as test_client:
        yield test_client


def test_app_works_under_a_subpath(subpath_client, tone):
    page = subpath_client.get("/example/")
    assert page.status_code == 200 and '<base href="/example/">' in page.text
    assert subpath_client.get("/example/static/app.js").status_code == 200
    assert upload(subpath_client, tone, prefix="/example").status_code == 201
    assert len(subpath_client.get("/example/api/jobs").json()["jobs"]) == 1


def test_bare_subpath_redirects_to_the_slash(subpath_client):
    response = subpath_client.get("/example?x=1", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (308, "/example/?x=1")


def test_a_proxy_that_strips_the_prefix_also_works(subpath_client):
    assert subpath_client.get("/api/health").status_code == 200
    assert '<base href="/example/">' in subpath_client.get("/").text


def test_similar_prefixes_are_not_mistaken_for_the_subpath(subpath_client):
    assert subpath_client.get("/examples/api/health").status_code == 404


def test_the_page_and_everything_it_loads_is_served(subpath_client):
    page = subpath_client.get("/example/").text
    assert "{{BASE}}" not in page
    # The Content-Security-Policy allows no inline script or style.
    assert not re.search(r"<style|\sstyle=|\son[a-z]+=|<script(?![^>]*\ssrc=)", page)
    names = set(re.findall(r'(?:href|src)="(static/[^"]+)"', page))
    for script in [n for n in names if n.endswith(".js")]:
        source = subpath_client.get(f"/example/{script}").text
        names |= {f"static/{m}" for m in re.findall(r'from "\./([^"]+)"', source)}
    css = subpath_client.get("/example/static/style.css").text
    names |= {f"static/{m}" for m in re.findall(r'url\("([^"]+)"\)', css)}
    assert {"static/app.js", "static/player.js", "static/fonts/archivo-latin.woff2"} <= names
    for name in names:
        assert subpath_client.get(f"/example/{name}").status_code == 200, name
    font = subpath_client.get("/example/static/fonts/archivo-latin.woff2")
    assert font.headers["content-type"] == "font/woff2"


# -- password -----------------------------------------------------------------

@pytest.fixture
def locked(settings, store):
    app = create_app(replace(settings, password="correct horse", base_path="/example"))
    with TestClient(app, base_url="https://testserver", headers={"X-Visit": VISIT}) as test_client:
        yield test_client


def sign_in(client, password, **headers):
    return client.post("/example/api/login", json={"password": password},
                       headers={**HEADERS, **headers})


def test_password_protects_every_data_route(locked, tone):
    assert locked.get("/example/").status_code == 200  # the sign-in screen itself
    assert locked.get("/example/api/session").json() == {
        "auth_required": True, "authenticated": False}
    for path in ("jobs", "config", "jobs/" + "0" * 32, "jobs/" + "0" * 32 + "/zip"):
        assert locked.get(f"/example/api/{path}").status_code == 401, path
    assert upload(locked, tone, prefix="/example").status_code == 401


def test_signing_in_sets_a_tight_cookie(locked):
    assert sign_in(locked, "wrong").status_code == 401
    response = sign_in(locked, "correct horse", **{"X-Forwarded-Proto": "https"})
    assert response.status_code == 204
    cookie = response.headers["set-cookie"].lower()
    for part in ("httponly", "samesite=strict", "secure", "path=/example/"):
        assert part in cookie
    assert locked.get("/example/api/jobs").status_code == 200
    locked.post("/example/api/logout", headers=HEADERS)
    assert locked.get("/example/api/jobs").status_code == 401


def test_forged_cookies_are_rejected(locked):
    for value in ("9999999999.deadbeef", "abc", "1.x", "²."):
        locked.cookies.clear()
        response = locked.get("/example/api/jobs",
                              headers={"cookie": f"stem_session={value}".encode("latin-1")})
        assert response.status_code == 401, value


def test_guessing_is_slowed_to_a_stop(locked, monkeypatch):
    import asyncio

    async def no_wait(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    codes = [sign_in(locked, f"guess{i}").status_code for i in range(10)]
    assert codes[:8] == [401] * 8 and codes[8:] == [429, 429]
    assert sign_in(locked, "correct horse").status_code == 429


def test_odd_password_text_is_refused_cleanly(locked):
    response = locked.post("/example/api/login", content=b'{"password": "\\ud800"}',
                           headers=HEADERS)
    assert response.status_code == 401


def test_allowed_hosts(settings, store):
    with TestClient(create_app(replace(settings, allowed_hosts=("music.example.com",)))) as client:
        assert client.get("/api/health", headers={"host": "evil.test"}).status_code == 400
        assert client.get("/api/health", headers={"host": "music.example.com"}).status_code == 200


@pytest.mark.parametrize("raw, expected", [
    ("../../etc/passwd.mp3", "passwd.mp3"),
    ("C:\\Music\\track.wav", "track.wav"),
    ("..hidden.wav", "hidden.wav"),
    ("new\nline.wav", "newline.wav"),
])
def test_uploaded_names_are_reduced_to_a_plain_file_name(raw, expected):
    assert clean_name(raw) == expected


def test_download_names_are_safe_on_every_system():
    assert download_name('AC/DC: "Live"? (Vocals)', "wav") == "AC_DC_ _Live__ (Vocals).wav"
    assert len(download_name("é" * 500, "wav").encode()) <= 205
