"""How fast this machine splits, and how much memory it takes.

    docker compose run --rm worker python -m app.benchmark
"""

from __future__ import annotations

import argparse
import resource
import subprocess
import sys
import time

import numpy as np

from .config import Settings, available_cpus
from .separate import Engines


def measure(quality: str, seconds: int) -> None:
    settings = Settings.from_env()
    threads = settings.threads or available_cpus()
    mix = (np.random.default_rng(0).standard_normal((seconds * 44100, 2)) * 0.1).astype(np.float32)
    engine = Engines(settings.models_dir, threads).get(quality)
    started = time.perf_counter()
    engine.split(mix, lambda start, blocks: None, lambda fraction: None)
    elapsed = time.perf_counter() - started
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"{quality:5s}  threads={threads}  {elapsed / seconds * 60:6.1f} s per minute of audio"
          f"  (4 min track: {elapsed / seconds * 4:.1f} min)  peak memory {peak_mb:.0f} MB",
          flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quality", nargs="?", choices=["quick", "best"])
    parser.add_argument("--seconds", type=int, default=60, help="length of the test signal")
    args = parser.parse_args()
    if args.quality:
        measure(args.quality, args.seconds)
        return
    for quality in ("quick", "best"):  # one process each, so peaks don't mix
        subprocess.run([sys.executable, "-m", "app.benchmark", quality, "--seconds",
                        str(args.seconds)], check=True)


if __name__ == "__main__":
    main()
