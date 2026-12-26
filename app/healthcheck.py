"""Container health checks: `python -m app.healthcheck web|worker`."""

from __future__ import annotations

import sys
import urllib.request

from .config import Settings
from .jobs import JobStore


def main(role: str) -> int:
    settings = Settings.from_env()
    if role == "web":
        url = f"http://127.0.0.1:{settings.port}/api/health"
        with urllib.request.urlopen(url, timeout=5) as response:
            return 0 if response.status == 200 else 1
    if role == "worker":
        age = JobStore(settings.data_dir).heartbeat_age()
        return 0 if age is not None and age < 180 else 1
    print("usage: python -m app.healthcheck web|worker", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
