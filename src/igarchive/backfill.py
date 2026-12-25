"""Fill in music for posts captured before a crawl recorded it (KE-025).

New downloads get their music during the crawl; this is for older archives. It asks
the mobile API about each music-less post and patches `profile.json` in place. Media
is untouched. Run it via `scripts/backfill_music.py <username>`.

Resumable: writes profile.json atomically after every post; posts that already have
music WITH snippet timing are skipped, so re-running continues where it stopped.
"""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path

import httpx
from instaloader import Post
from instaloader.exceptions import (
    BadResponseException,
    QueryReturnedBadRequestException,
    QueryReturnedNotFoundException,
)

from .fetcher import Throttle
from .media import download
from .mobile import post_info
from .music import extract_music
from .schema import Archive, Music
from .session import load_saved


def write_atomic(path: Path, archive: Archive) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(archive.model_dump_json(indent=2), encoding="utf-8")
    os.replace(tmp, path)


def backfill(username: str, archives_root: Path) -> int:
    """Add music (and audio files) to music-less posts in an archive. Returns the
    number of posts updated.
    """
    archive_dir = archives_root / username
    profile_path = archive_dir / "profile.json"
    archive = Archive.model_validate_json(profile_path.read_text(encoding="utf-8"))

    loader = load_saved(archives_root)
    if loader is None:
        raise RuntimeError("No valid session — import one in the app first.")

    throttle = Throttle(on_pause=lambda msg: print(msg) if msg else None)
    throttle.pace(loader.context)
    updated = 0
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for p in archive.posts:
            # Skip only when we already have music WITH snippet timing; re-probe
            # music-bearing posts captured before snippet support existed.
            if p.music is not None and p.music.snippet_start_ms is not None:
                continue
            try:
                mediaid = Post.shortcode_to_mediaid(p.shortcode)
                info = throttle.call(partial(post_info, loader.context, mediaid))
            except (
                BadResponseException,
                QueryReturnedBadRequestException,
                QueryReturnedNotFoundException,
            ) as e:
                # Deleted/unavailable post — it lives only in the archive now; no
                # metadata to fetch. A gap, not a crash. Anything else (403, network)
                # would fail for every post, so it stops the run.
                print(f"{p.shortcode}: unavailable on Instagram ({type(e).__name__}) — skipped")
                continue
            extracted = extract_music(info)
            if extracted is None:
                print(f"{p.shortcode}: no music")
                continue
            # Reels: reuse the m4a already stream-copied from the mp4. Otherwise, take
            # the direct asset URL when Instagram exposed one (KE-009).
            audio_rel = next((m.audio_local_path for m in p.media if m.audio_local_path), None)
            if audio_rel is None and extracted.audio_url:
                rel = f"media/{p.shortcode}/music.m4a"
                if (archive_dir / rel).exists():  # downloaded on a previous pass
                    audio_rel = rel
                else:
                    try:
                        throttle.call(
                            partial(download, client, extracted.audio_url, archive_dir / rel, None)
                        )
                        audio_rel = rel
                    except httpx.HTTPError as e:  # a missing audio file is a gap, not a failure
                        print(f"{p.shortcode}: audio unavailable ({type(e).__name__})")
            p.music = Music(
                title=extracted.title,
                artist=extracted.artist,
                audio_id=extracted.audio_id,
                audio_local_path=audio_rel,
                snippet_start_ms=extracted.snippet_start_ms,
                snippet_duration_ms=extracted.snippet_duration_ms,
            )
            updated += 1
            print(
                f"{p.shortcode}: {extracted.title or '?'} — {extracted.artist or ''}"
                f"{' [audio saved]' if audio_rel else ' [no audio file]'}"
            )
            archive.capture_stats.audio_files_missing = sum(
                1 for x in archive.posts if x.music and not x.music.audio_local_path
            )
            write_atomic(profile_path, archive)

    print(f"\nDone: music added to {updated} posts ({throttle.requests_made} requests used).")
    return updated
