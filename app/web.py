"""The HTTP side: takes uploads, reports on the queue and serves the stems.

It never opens an uploaded file. The only audio it processes is its own
finished stems, when converting them for download.

Each open page gets its own tracks, told apart by a random id it sends as
X-Visit, and they are wiped when it says goodbye or falls silent. File names are
sent in a header rather than the address, so that no access log records them.

    python -m app.web
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import secrets
import shutil
import time
import zipfile
from functools import wraps
from pathlib import Path
from urllib.parse import quote, unquote

from anyio import to_thread
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, audio
from .config import Settings
from .jobs import QUALITIES, STEMS, VISIT_ID, JobGone, JobStore
from .safelog import where

log = logging.getLogger("web")

STATIC = Path(__file__).parent / "static"
mimetypes.add_type("font/woff2", ".woff2")  # not in the slim image's own list
COOKIE = "stem_session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_PARALLEL_UPLOADS = 4
UPLOAD_IDLE_SECONDS = 60
WORKER_SILENT_SECONDS = 180
SWEEP_SECONDS = 30
_FULL = ("The server's temporary space is full. Delete tracks you've downloaded, "
         "then try again.")
_LEFT = "This page was closed. Refresh it and add the track again."

SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self' data:; media-src 'self'; connect-src 'self'; manifest-src 'self'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}
_LABELS = {"vocals": "Vocals", "drums": "Drums", "bass": "Bass", "other": "Other",
           "instrumental": "Instrumental"}


class Guard:
    """ASGI wrapper: serve under BASE_PATH and add the security headers.

    The prefix is stripped here if present, so a reverse proxy may pass it
    through or remove it; both work.
    """

    def __init__(self, app, base_path: str):
        self.app, self.base_path = app, base_path

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, base = scope["path"], self.base_path
        if base and path == base:
            query = scope.get("query_string", b"").decode("latin-1")
            target = f"{base}/" + (f"?{query}" if query else "")
            return await RedirectResponse(target, status_code=308)(scope, receive, send)
        if base and path.startswith(base + "/"):
            scope = dict(scope, path=path[len(base):])
            scope.pop("raw_path", None)

        started = False

        async def send_with_headers(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                extra = dict(SECURITY_HEADERS)
                extra["cache-control"] = (
                    "no-cache" if scope["path"].startswith("/static/") else "no-store"
                )
                headers += [(k.encode(), v.encode()) for k, v in extra.items()
                            if k.encode() not in present]
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as exc:
            # Caught here so the server doesn't print the message, which can
            # quote a track's name. A response already under way is cut short.
            log.error("request failed: %s", where(exc))
            if not started:
                await JSONResponse({"error": "Something went wrong on the server."},
                                   status_code=500)(scope, receive, send_with_headers)


class Sessions:
    """The optional shared password: signed cookies and a brake on guessing."""

    WINDOW = 300.0

    def __init__(self, password: str, data_dir: Path):
        self.required = bool(password)
        self._password = password.encode()
        self._key = hmac.new(_server_secret(data_dir), self._password, hashlib.sha256).digest()
        self._failures: dict[str, list[float]] = {}

    def check_password(self, attempt: str) -> bool:
        # JSON can carry lone surrogates, which the default encoder rejects.
        return hmac.compare_digest(attempt.encode("utf-8", "surrogatepass"), self._password)

    def issue(self) -> str:
        expiry = str(int(time.time()) + SESSION_SECONDS)
        return f"{expiry}.{self._sign(expiry)}"

    def valid(self, token: str) -> bool:
        expiry, _, signature = token.partition(".")
        return (expiry.isascii() and expiry.isdigit() and int(expiry) > time.time()
                and hmac.compare_digest(signature.encode(), self._sign(expiry).encode()))

    def _sign(self, expiry: str) -> str:
        return hmac.new(self._key, expiry.encode(), hashlib.sha256).hexdigest()

    def blocked(self, client: str) -> bool:
        now = time.monotonic()
        for key, times in list(self._failures.items()):
            times[:] = [t for t in times if now - t < self.WINDOW]
            if not times:
                del self._failures[key]
        total = sum(len(t) for t in self._failures.values())
        return len(self._failures.get(client, ())) >= 8 or total >= 100

    def failed(self, client: str) -> None:
        self._failures.setdefault(client, []).append(time.monotonic())


def _server_secret(data_dir: Path) -> bytes:
    path = data_dir / "secret"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes()
    value = secrets.token_bytes(32)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(value)
    return value


def clean_name(raw: str) -> str:
    """The uploaded file's name, for display and downloads only, never as a path."""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip().lstrip(".")
    stem, suffix = os.path.splitext(name)
    return stem[:150] + suffix[:10]


def download_name(title: str, extension: str) -> str:
    safe = "".join("_" if c in '/\\:*?"<>|' else c for c in title if c.isprintable()).strip(" .")
    safe = safe.encode("utf-8")[:200].decode("utf-8", "ignore") or "stems"
    return f"{safe}.{extension}"


def _stems_param(request: Request, default: tuple = ()) -> list[str]:
    raw = request.query_params.get("stems", "")
    names = [n for n in raw.split(",") if n] or list(default)
    if not names or len(set(names)) != len(names) or any(n not in STEMS for n in names):
        raise HTTPException(400, "Choose stems from: " + ", ".join(STEMS))
    return names


def _format_param(request: Request) -> str:
    fmt = request.query_params.get("format", "wav")
    if fmt not in audio.EXPORT_FORMATS:
        raise HTTPException(400, "Choose a format from: " + ", ".join(audio.EXPORT_FORMATS))
    return fmt


def create_app(settings: Settings) -> Guard:
    store = JobStore(settings.data_dir)
    sessions = Sessions(settings.password, settings.data_dir)
    exports = settings.data_dir / "exports"
    exports.mkdir(exist_ok=True)
    for leftover in exports.iterdir():
        leftover.unlink(missing_ok=True)
    # One conversion at a time: each runs several ffmpeg processes, and the
    # container's process limit is deliberately tight. Waiting happens in the
    # event loop, so queued downloads don't tie up threads.
    export_slot = asyncio.Semaphore(1)
    uploading = 0
    limit_bytes = settings.max_upload_mb * 1024 * 1024
    base = settings.base_path

    # -- guards ---------------------------------------------------------------

    def authenticated(request: Request) -> bool:
        return not sessions.required or sessions.valid(request.cookies.get(COOKIE, ""))

    def require_same_origin(request: Request) -> None:
        # A custom header can't be sent cross-origin without a CORS preflight,
        # which this app never approves.
        if request.headers.get("x-requested-with") != "stem-splitter":
            raise HTTPException(403, "Missing X-Requested-With: stem-splitter header.")
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise HTTPException(403, "Cross-site requests are not allowed.")

    def protected(endpoint):
        @wraps(endpoint)
        async def wrapper(request: Request):
            if request.method not in ("GET", "HEAD"):
                require_same_origin(request)
            if not authenticated(request):
                raise HTTPException(401, "Enter the password to continue.")
            return await endpoint(request)

        return wrapper

    def visit_of(request: Request) -> str:
        visit = request.headers.get("x-visit", "")
        if not VISIT_ID.fullmatch(visit):
            raise HTTPException(400, "Send the page's id as an X-Visit header.")
        return visit

    def short_of_room() -> bool:
        return store.free_bytes() < settings.min_free_mb * 1024 * 1024

    def load(request: Request) -> dict:
        job = store.get(request.path_params["job_id"])
        if job is None:
            raise HTTPException(404, "That track isn't here. It may have expired.")
        return job

    def with_stems(request: Request) -> dict:
        job = load(request)
        if not job["quality"]:
            raise HTTPException(409, "This track has not been split yet.")
        return job

    # -- representations ------------------------------------------------------

    def public(job: dict, positions: dict, waiting: bool | None = None) -> dict:
        ready = bool(job["quality"])
        resting = job["status"] in ("done", "failed")
        has_input = (store.path(job["id"]) / job["input"]).is_file()
        version = int(job["finished_at"] or 0) if resting else 0
        url = f"api/jobs/{job['id']}"
        keys = ("id", "name", "title", "status", "stage", "progress", "eta_seconds", "requested",
                "quality", "duration", "bpm", "key", "camelot", "gain_db", "error", "created_at",
                "finished_at")
        data = {k: job.get(k) for k in keys}
        data["queue_position"] = positions.get(job["id"])
        if waiting is None:
            waiting = short_of_room() and store.has_finished_tracks()
        data["waiting_for_space"] = job["status"] == "queued" and waiting
        data["can_improve"] = resting and job["quality"] == "quick" and has_input
        data["can_retry"] = job["status"] == "failed" and has_input
        data["can_cancel"] = not resting and job["quality"] == "quick"
        data["stems"] = [
            {"name": name, "preview": f"{url}/preview/{name}?v={version}",
             "flac_bytes": job.get("sizes", {}).get(name)}
            for name in STEMS
        ] if ready else []
        return data

    def positions() -> dict:
        return {job["id"]: index + 1 for index, job in enumerate(store.queue())}

    def queue_again(job: dict, quality: str) -> dict:
        try:
            store.clear_cancel(job["id"])
            return store.update(job["id"], status="queued", requested=quality, stage=None,
                                progress=0.0, eta_seconds=None, attempts=0, error=None,
                                finished_at=None, queued_at=time.time())
        except JobGone:
            raise HTTPException(404, "That track isn't here. It may have expired.") from None

    # -- pages and status -----------------------------------------------------

    async def index(request: Request):
        page = (STATIC / "index.html").read_text("utf-8")
        return HTMLResponse(page.replace("{{BASE}}", f"{base}/"))

    async def health(request: Request):
        age = store.heartbeat_age()
        worker = "ok" if age is not None and age < WORKER_SILENT_SECONDS else "down"
        return JSONResponse({"ok": True, "worker": worker})

    async def session(request: Request):
        return JSONResponse({"auth_required": sessions.required,
                             "authenticated": authenticated(request)})

    async def login(request: Request):
        require_same_origin(request)
        client = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
        if sessions.blocked(client):
            raise HTTPException(429, "Too many wrong passwords. Wait a few minutes.")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 4096:
                raise HTTPException(413, "Request too large.")
        try:
            attempt = str(json.loads(body)["password"])
        except (ValueError, KeyError, TypeError):
            raise HTTPException(400, "Send JSON with a password field.") from None
        if not sessions.required or not sessions.check_password(attempt):
            sessions.failed(client)
            await asyncio.sleep(0.5)
            raise HTTPException(401, "Wrong password.")
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE, sessions.issue(), max_age=SESSION_SECONDS, path=f"{base}/",
            httponly=True, samesite="strict",
            secure=request.headers.get("x-forwarded-proto") == "https",
        )
        return response

    async def logout(request: Request):
        require_same_origin(request)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path=f"{base}/")
        return response

    @protected
    async def config(request: Request):
        return JSONResponse({
            "version": __version__,
            "max_upload_mb": settings.max_upload_mb,
            "max_duration_min": settings.max_duration_min,
            "max_queue": settings.max_queue,
            "idle_minutes": settings.idle_minutes,
            "upload_extensions": audio.UPLOAD_EXTENSIONS,
            "formats": list(audio.EXPORT_FORMATS),
            "stems": STEMS,
        })

    # -- jobs -----------------------------------------------------------------

    @protected
    async def list_jobs(request: Request):
        visit = visit_of(request)
        store.heard_from(visit)
        jobs = [] if store.has_left(visit) else store.of_visit(visit)
        order = positions()
        waiting = short_of_room() and store.has_finished_tracks()
        return JSONResponse({"jobs": [public(j, order, waiting) for j in jobs]})

    async def goodbye(request: Request):
        """The page is being closed or refreshed: wipe what it uploaded."""
        # Sent with sendBeacon, which can't add our custom header. The id in the
        # body is a secret only that page has, so it proves as much.
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise HTTPException(403, "Cross-site requests are not allowed.")
        if not authenticated(request):
            raise HTTPException(401, "Enter the password to continue.")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 64:
                raise HTTPException(413, "Request too large.")
        visit = body.decode("latin-1")
        if not VISIT_ID.fullmatch(visit):
            raise HTTPException(400, "Send the page's id.")
        await to_thread.run_sync(store.leave, visit)
        return Response(status_code=204)

    @protected
    async def create_job(request: Request):
        nonlocal uploading
        visit = visit_of(request)
        name = clean_name(unquote(request.headers.get("x-file-name", "")))
        extension = Path(name).suffix.lower()
        if extension not in audio.UPLOAD_EXTENSIONS:
            raise HTTPException(415, "Use an audio file: " + " ".join(audio.UPLOAD_EXTENSIONS))
        quality = request.query_params.get("quality", "quick")
        if quality not in QUALITIES:
            raise HTTPException(400, "quality must be quick or best")
        declared = request.headers.get("content-length", "")
        declared = int(declared) if declared.isdigit() else 0
        if declared > limit_bytes:
            raise HTTPException(413, f"Files can be up to {settings.max_upload_mb} MB.")
        waiting = sum(j["status"] in ("queued", "processing") for j in store.all())
        if waiting + uploading >= settings.max_queue:
            raise HTTPException(429, "The queue is full. Try again when a track has finished.")
        if uploading >= MAX_PARALLEL_UPLOADS:
            raise HTTPException(429, "Too many uploads at once.", headers={"retry-after": "5"})
        if store.free_bytes() - declared < settings.min_free_mb * 1024 * 1024:
            raise HTTPException(507, _FULL)
        if not store.see(visit):
            raise HTTPException(410, _LEFT)

        uploading += 1
        staging = None
        try:
            job_id, staging = store.create_staging()
            digest, size = hashlib.sha256(), 0
            stream = request.stream().__aiter__()
            with open(staging / f"input{extension}", "wb") as handle:
                while True:
                    try:
                        chunk = await asyncio.wait_for(stream.__anext__(), UPLOAD_IDLE_SECONDS)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        raise HTTPException(408, "The upload stalled.") from None
                    size += len(chunk)
                    if size > limit_bytes:
                        raise HTTPException(
                            413, f"Files can be up to {settings.max_upload_mb} MB.")
                    digest.update(chunk)
                    handle.write(chunk)
            if size == 0:
                raise HTTPException(400, "The file is empty.")

            # The same file again: reuse what we have instead of splitting twice.
            existing = store.find_duplicate(digest.hexdigest(), visit)
            if existing:
                # A file that was rejected is gone, so it can't be queued again.
                kept = (store.path(existing["id"]) / existing["input"]).is_file()
                if existing["status"] == "failed" and kept:
                    existing = queue_again(existing, quality)
                elif (existing["status"] == "done" and quality == "best"
                      and existing["quality"] == "quick"):
                    existing = queue_again(existing, quality)
                return JSONResponse({"job": public(existing, positions()), "duplicate": True})

            now = time.time()
            job = {
                "id": job_id, "visit": visit, "name": name, "title": Path(name).stem,
                "input": f"input{extension}", "sha256": digest.hexdigest(), "size": size,
                "status": "queued", "stage": None, "progress": 0.0, "eta_seconds": None,
                "attempts": 0, "requested": quality, "quality": None, "error": None,
                "duration": None, "bpm": None, "key": None, "camelot": None, "gain_db": 0.0,
                "sizes": {}, "created_at": now, "queued_at": now, "finished_at": None,
            }
            store.commit(staging, job)
            if store.has_left(visit):  # it said goodbye while the file was coming in
                store.delete(job_id)
                raise HTTPException(410, _LEFT)
            log.info("queued job=%s bytes=%d quality=%s", job_id, size, quality)
            return JSONResponse({"job": public(job, positions()), "duplicate": False},
                                status_code=201)
        except ClientDisconnect:
            return Response(status_code=400)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise HTTPException(507, _FULL) from None
            raise
        finally:
            uploading -= 1
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)  # gone already if committed

    @protected
    async def get_job(request: Request):
        return JSONResponse(public(load(request), positions()))

    @protected
    async def delete_job(request: Request):
        if not store.delete(load(request)["id"]):
            raise HTTPException(404, "That track isn't here. It may have expired.")
        return Response(status_code=204)

    @protected
    async def improve_job(request: Request):
        job = load(request)
        if not public(job, {})["can_improve"]:
            raise HTTPException(409, "This track can't be improved right now.")
        return JSONResponse(public(queue_again(job, "best"), positions()))

    @protected
    async def cancel_improve(request: Request):
        """Stop an "improve" and keep the quick stems."""
        job = load(request)
        if not public(job, {})["can_cancel"]:
            raise HTTPException(409, "There is nothing to cancel on this track.")
        try:
            store.request_cancel(job["id"])
            if job["status"] == "queued":  # nobody is working on it, so rest it now
                job = store.keep_quick(job["id"])
        except JobGone:
            raise HTTPException(404, "That track isn't here. It may have expired.") from None
        return JSONResponse(public(job, positions()))

    @protected
    async def retry_job(request: Request):
        job = load(request)
        if not public(job, {})["can_retry"]:
            raise HTTPException(409, "This track can't be retried.")
        return JSONResponse(public(queue_again(job, job["requested"]), positions()))

    # -- audio ----------------------------------------------------------------

    @protected
    async def peaks(request: Request):
        # The track's own waveform is there once decoded; the stems' once split.
        path = store.path(load(request)["id"]) / "peaks.json"
        if not path.is_file():
            raise HTTPException(409, "The waveform isn't ready yet.")
        return FileResponse(path, media_type="application/json")

    @protected
    async def preview(request: Request):
        job = with_stems(request)
        name = request.path_params["stem"]
        path = store.path(job["id"]) / "preview" / f"{name}.mp3"
        if name not in STEMS or not path.is_file():
            raise HTTPException(404, "No such stem.")
        return FileResponse(path, media_type="audio/mpeg")

    async def convert(sources: list, fmt: str, title: str) -> Path:
        target = exports / f"{secrets.token_hex(16)}.{audio.EXPORT_FORMATS[fmt][0]}"
        async with export_slot:
            try:
                await to_thread.run_sync(audio.export, sources, target, fmt, title)
            except BaseException as exc:
                target.unlink(missing_ok=True)
                if isinstance(exc, Exception) and store.free_bytes() < 16 * 1024 * 1024:
                    raise HTTPException(507, _FULL) from None
                raise
        return target

    def sources_for(job: dict, names: list) -> list:
        return [store.path(job["id"]) / "stems" / f"{n}.flac" for n in names]

    def label(names: list) -> str:
        if set(names) == {"drums", "bass", "other"}:
            return "Instrumental"
        return " + ".join(_LABELS[n] for n in STEMS if n in names)

    @protected
    async def download(request: Request):
        """One stem, or a mix of the chosen stems, in the chosen format."""
        job = with_stems(request)
        names, fmt = _stems_param(request), _format_param(request)
        extension, media_type, _ = audio.EXPORT_FORMATS[fmt]
        title = f"{job['title']} ({label(names)})"
        sources = sources_for(job, names)
        cleanup = None
        if fmt == "flac" and len(names) == 1:
            path = sources[0]  # already in this format
        else:
            path = await convert(sources, fmt, title)
            cleanup = BackgroundTask(path.unlink, missing_ok=True)
        return FileResponse(path, media_type=media_type,
                            filename=download_name(title, extension), background=cleanup)

    @protected
    async def download_zip(request: Request):
        job = with_stems(request)
        names, fmt = _stems_param(request, default=STEMS), _format_param(request)
        extension = audio.EXPORT_FORMATS[fmt][0]

        async def generate():
            buffer = _ZipBuffer()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
                for name in names:
                    title = f"{job['title']} ({_LABELS[name]})"
                    converted = await convert(sources_for(job, [name]), fmt, title)
                    try:
                        entry = zipfile.ZipInfo(download_name(title, extension),
                                                time.localtime()[:6])
                        with archive.open(entry, "w", force_zip64=True) as out, \
                                open(converted, "rb") as source:
                            while chunk := await to_thread.run_sync(source.read, 1 << 20):
                                out.write(chunk)
                                yield buffer.take()
                    finally:
                        converted.unlink(missing_ok=True)
            yield buffer.take()

        filename = download_name(f"{job['title']} (Stems)", "zip")
        return StreamingResponse(generate(), media_type="application/zip", headers={
            "content-disposition": f"attachment; filename*=utf-8''{quote(filename)}",
        })

    async def on_error(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code,
                            headers=exc.headers)

    async def on_crash(request: Request, exc: Exception):
        return JSONResponse({"error": "Something went wrong on the server."}, status_code=500,
                            headers=SECURITY_HEADERS)

    job_url = "/api/jobs/{job_id}"
    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/session", session),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/config", config),
        Route("/api/goodbye", goodbye, methods=["POST"]),
        Route("/api/jobs", list_jobs, methods=["GET"]),
        Route("/api/jobs", create_job, methods=["POST"]),
        Route(job_url, get_job, methods=["GET"]),
        Route(job_url, delete_job, methods=["DELETE"]),
        Route(job_url + "/improve", improve_job, methods=["POST"]),
        Route(job_url + "/retry", retry_job, methods=["POST"]),
        Route(job_url + "/cancel", cancel_improve, methods=["POST"]),
        Route(job_url + "/peaks", peaks),
        Route(job_url + "/preview/{stem}", preview),
        Route(job_url + "/download", download),
        Route(job_url + "/zip", download_zip),
        Mount("/static", StaticFiles(directory=STATIC)),
    ]
    hosts = list(settings.allowed_hosts)
    if "*" not in hosts:
        hosts += ["127.0.0.1", "localhost"]  # the container's own health check

    async def tidy(stop: asyncio.Event):
        while not stop.is_set():
            try:
                for job_id in await to_thread.run_sync(store.sweep, settings.idle_minutes * 60):
                    log.info("wiped job=%s", job_id)
            except Exception as exc:
                log.error("tidying failed: %s", where(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), SWEEP_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        stop = asyncio.Event()
        task = asyncio.create_task(tidy(stop))
        try:
            yield
        finally:
            stop.set()
            await task

    app = Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)],
        exception_handlers={HTTPException: on_error, Exception: on_crash},
    )
    return Guard(app, base)


class _ZipBuffer:
    """A write-only file for zipfile; `take` empties it into the response."""

    def __init__(self):
        self._parts: list[bytes] = []

    def write(self, data) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data, self._parts = b"".join(self._parts), []
        return data


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.umask(0o077)
    settings = Settings.from_env()
    if not settings.password:
        log.warning("No APP_PASSWORD set: anyone who can reach this address can use it.")
    # No access log: it would be a list of who asked for what.
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port,
                server_header=False, proxy_headers=False, limit_concurrency=64,
                timeout_keep_alive=5, timeout_graceful_shutdown=10, access_log=False)


if __name__ == "__main__":
    main()
