"""Settings, all read from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")


def normalize_base_path(raw: str) -> str:
    """Turn user input into '' (site root) or '/a/b' with no trailing slash.

    The value is written into the HTML <base> tag and into cookie paths, so
    only characters that are safe in both are accepted.
    """
    parts = [p for p in raw.strip().split("/") if p]
    for part in parts:
        if not _PATH_SEGMENT.fullmatch(part) or part in (".", ".."):
            raise ValueError(f"BASE_PATH contains an unsupported segment: {part!r}")
    return "".join(f"/{p}" for p in parts)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _int(name: str, default: int, minimum: int = 0) -> int:
    value = int(_env(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _password() -> str:
    """APP_PASSWORD_FILE (a mounted secret) wins over APP_PASSWORD."""
    path = _env("APP_PASSWORD_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get("APP_PASSWORD", "").strip()


@dataclass(frozen=True)
class Settings:
    base_path: str = ""
    data_dir: Path = Path("/data")
    models_dir: Path = Path("/models")
    host: str = "0.0.0.0"
    port: int = 8080
    allowed_hosts: tuple[str, ...] = ("*",)
    password: str = ""
    max_upload_mb: int = 300
    max_duration_min: int = 15
    max_queue: int = 30
    idle_minutes: int = 30  # wipe a page's tracks after this long without it
    min_free_mb: int = 768  # temporary space to keep free for splitting
    threads: int = 0  # 0 = use every CPU the container is allowed

    @classmethod
    def from_env(cls) -> Settings:
        hosts = tuple(h.strip() for h in _env("ALLOWED_HOSTS", "*").split(",") if h.strip())
        return cls(
            base_path=normalize_base_path(_env("BASE_PATH")),
            data_dir=Path(_env("DATA_DIR", "/data")),
            models_dir=Path(_env("MODELS_DIR", "/models")),
            host=_env("HOST", "0.0.0.0"),
            port=_int("PORT", 8080, 1),
            allowed_hosts=hosts or ("*",),
            password=_password(),
            max_upload_mb=_int("MAX_UPLOAD_MB", 300, 1),
            max_duration_min=_int("MAX_DURATION_MIN", 15, 1),
            max_queue=_int("MAX_QUEUE", 30, 1),
            idle_minutes=_int("IDLE_MINUTES", 30, 1),
            min_free_mb=_int("MIN_FREE_MB", 768),
            threads=_int("THREADS", 0),
        )


def available_cpus(cgroup_cpu_max: Path = Path("/sys/fs/cgroup/cpu.max")) -> int:
    """CPUs this process may really use, honouring the container's CPU limit.

    os.cpu_count() reports the host's cores even inside a limited container,
    which would start more threads than the quota can run.
    """
    cpus = len(os.sched_getaffinity(0))
    try:
        quota, period = cgroup_cpu_max.read_text().split()
        if quota != "max":
            cpus = min(cpus, int(quota) // int(period))
    except (OSError, ValueError):
        pass
    return max(1, cpus)
