"""Add missing song info to an archive made before downloads captured it (KE-025).

Usage:  .venv\\Scripts\\python.exe scripts\\backfill_music.py <username>

Resumable: run it again to continue.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from instaloader.exceptions import InstaloaderException

from igarchive.backfill import backfill
from igarchive.fetcher import FatalFetchError


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: backfill_music.py <username>")
    try:
        backfill(sys.argv[1], Path("archives"))
    except (RuntimeError, FatalFetchError, InstaloaderException) as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
