"""Backfill creator-chosen cover images for video media in an existing archive.

Usage:  .venv\\Scripts\\python.exe scripts\\backfill_covers.py <username>

Resumable: skips items that already have a thumbnail; writes atomically per post.
"""

from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx
from instaloader import Post
from instaloader.exceptions import (
    BadResponseException,
    InstaloaderException,
    QueryReturnedBadRequestException,
    QueryReturnedNotFoundException,
)

from igarchive.backfill import write_atomic
from igarchive.fetcher import FatalFetchError, Throttle
from igarchive.media import download
from igarchive.mobile import media_files, post_info
from igarchive.schema import Archive
from igarchive.session import load_saved


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage: backfill_covers.py <username>")
    username = sys.argv[1]
    archives_root = Path("archives")
    archive_dir = archives_root / username
    profile_path = archive_dir / "profile.json"
    archive = Archive.model_validate_json(profile_path.read_text(encoding="utf-8"))

    loader = load_saved(archives_root)
    if loader is None:
        sys.exit("No valid session — import one in the app first.")

    throttle = Throttle(on_pause=lambda msg: print(msg) if msg else None)
    throttle.pace(loader.context)
    updated = 0
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for p in archive.posts:
            videos = [
                (i, m)
                for i, m in enumerate(p.media, start=1)
                if m.kind == "video" and not m.thumbnail_local_path
            ]
            if not videos:
                continue
            try:
                mediaid = Post.shortcode_to_mediaid(p.shortcode)
                files = media_files(throttle.call(partial(post_info, loader.context, mediaid)))
            except (
                BadResponseException,
                QueryReturnedBadRequestException,
                QueryReturnedNotFoundException,
            ) as e:
                print(f"{p.shortcode}: unavailable on Instagram ({type(e).__name__}) — skipped")
                continue
            for i, m in videos:
                cover_url = files[i - 1].cover_url if i <= len(files) else None
                if not cover_url:
                    print(f"{p.shortcode}[{i}]: no cover in metadata")
                    continue
                rel = f"media/{p.shortcode}/{i:03d}_cover.jpg"
                try:
                    throttle.call(partial(download, client, cover_url, archive_dir / rel, None))
                except httpx.HTTPError:  # a cover is a nice-to-have
                    print(f"{p.shortcode}[{i}]: cover download failed")
                    continue
                m.thumbnail_local_path = rel
                updated += 1
                print(f"{p.shortcode}[{i}]: cover saved")
            write_atomic(profile_path, archive)

    print(f"\nDone: {updated} covers added ({throttle.requests_made} requests used).")


if __name__ == "__main__":
    try:
        main()
    except (FatalFetchError, InstaloaderException) as e:
        sys.exit(str(e))
