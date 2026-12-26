"""Describing errors without repeating what was in somebody's track.

Error messages can quote file names and tags, and this app keeps those out of
its logs, so only the kind of error and the place are written down.
"""

from __future__ import annotations

import traceback
from pathlib import Path


def where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-4:]
    trail = " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(frames))
    kind = type(exc).__name__
    reason = getattr(exc, "strerror", None) or getattr(exc, "returncode", None)
    return f"{kind} ({reason}) at {trail}" if reason else f"{kind} at {trail}"
