#!/usr/bin/env python3
"""End-to-end check of a running install. Standard library only.

    python3 scripts/smoke_test.py http://127.0.0.1:8080 [password]

Include BASE_PATH in the address if you set one. Uploads a short generated
clip, splits it quickly and then at best quality, downloads the results, then
leaves the way a browser does and checks that the server kept nothing.
"""

import http.cookiejar
import io
import json
import math
import random
import secrets
import struct
import sys
import time
import urllib.error
import urllib.request
import wave
import zipfile

VISIT = secrets.token_hex(16)  # stands in for the browser page
HEADERS = {"X-Requested-With": "stem-splitter", "X-Visit": VISIT}
NAME = "Smoke%20Test%20Artist%20-%20Private%20Name.wav"


def clip(seconds=10, rate=44100):
    """Kick drum and a bass note at 120 BPM, different on every run."""
    noise = random.Random()
    frames = bytearray()
    for i in range(seconds * rate):
        t = i / rate
        beat = t % 0.5
        value = 0.6 * math.sin(2 * math.pi * 60 * beat) * math.exp(-beat * 18)
        value += 0.2 * math.sin(2 * math.pi * 110 * t) + noise.uniform(-0.002, 0.002)
        sample = int(max(-1, min(1, value)) * 32000)
        frames += struct.pack("<hh", sample, sample)
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))
    return out.getvalue()


def main(base, password=""):
    base = base.rstrip("/")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(path, data=None, method=None, headers=HEADERS, expect=(200, 201, 204)):
        request = urllib.request.Request(f"{base}/{path}", data=data, method=method,
                                         headers=headers)
        try:
            with opener.open(request, timeout=300) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read()
        if status not in expect:
            sys.exit(f"FAIL {method or 'GET'} {path}: {status} {body[:300]!r}")
        return body

    health = json.loads(call("api/health"))
    print("health:", health)
    if password:
        call("api/jobs", expect=(401,))
        call("api/login", json.dumps({"password": password}).encode())
        print("password: required and accepted")

    call("api/jobs", b"x", headers={**HEADERS, "X-File-Name": "video.mp4"}, expect=(415,))
    named = {**HEADERS, "X-File-Name": NAME}
    job = json.loads(call("api/jobs?quality=quick", clip(), headers=named))["job"]

    def wait(label):
        started = time.monotonic()
        while time.monotonic() - started < 1200:
            current = json.loads(call(f"api/jobs/{job['id']}"))
            if current["status"] == "failed":
                sys.exit(f"FAIL {label}: {current['error']}")
            if current["status"] == "done":
                print(f"{label}: done in {time.monotonic() - started:.0f}s, "
                      f"{current['bpm']} BPM, key {current['key']}")
                return current
            time.sleep(2)
        sys.exit(f"FAIL {label}: timed out")

    wait("quick split")
    call(f"api/jobs/{job['id']}/improve", b"", "POST")
    wait("best split")
    for fmt in ("wav", "aiff", "flac", "mp3"):
        body = call(f"api/jobs/{job['id']}/download?stems=vocals&format={fmt}")
        print(f"download {fmt}: {len(body)} bytes")
    archive = zipfile.ZipFile(io.BytesIO(call(f"api/jobs/{job['id']}/zip?format=wav")))
    if archive.testzip() is not None or len(archive.namelist()) != 5:
        sys.exit("FAIL zip")
    print("zip:", ", ".join(archive.namelist()))
    call("api/goodbye", VISIT.encode())
    call(f"api/jobs/{job['id']}", expect=(404,))
    print("after leaving the page: gone")
    print("PASS")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(*sys.argv[1:3])
