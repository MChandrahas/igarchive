"""Instaloader library calls, pagination, rate limiting, backoff (D-002, D-008).

Every outbound request goes through Throttle.call() — no other module makes a
bare network call. Jittered sleeps (never a metronome — KE-003), exponential
backoff on 429, a hard per-session ceiling, 401 is fatal (KE-001). It is also the
one place a Stop request takes effect.
"""

from __future__ import annotations

import math
import random
import threading
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal, TypeVar

import httpx
import instaloader
import structlog
from instaloader.exceptions import (
    AbortDownloadException,
    BadResponseException,
    ConnectionException,
    LoginRequiredException,
    ProfileNotExistsException,
    QueryReturnedBadRequestException,
    QueryReturnedNotFoundException,
    TooManyRequestsException,
)

from . import media, mobile
from .music import extract_music
from .normalizer import ArchiveWriter
from .progress import Progress
from .schema import (
    CaptureOptions,
    Comment,
    FileRef,
    Highlight,
    HighlightItem,
    MediaItem,
    Music,
    Post,
    Profile,
)

T = TypeVar("T")
log = structlog.get_logger(__name__)

SLEEP_RANGE = (1.5, 4.5)  # jittered pause before every request
MAX_RETRIES = 5
REQUEST_CEILING = 800  # stop voluntarily before Instagram stops you


class FatalFetchError(Exception):
    """Halts the run cleanly. The message is user-facing and names the fix."""


class SessionExpired(FatalFetchError):
    def __init__(self) -> None:
        super().__init__("Your session expired — re-import it from your browser.")


class RequestCeilingReached(FatalFetchError):
    def __init__(self) -> None:
        super().__init__(
            "Session request ceiling reached — stopped on purpose to protect the account. "
            "Run again later; it resumes where it left off."
        )


class AccountFlagged(FatalFetchError):
    def __init__(self) -> None:
        super().__init__(
            "Instagram wants this account to confirm something before it continues. Open "
            "Instagram in your browser, clear any prompt, wait a few hours, then run again — "
            "it resumes where it left off."
        )


class Stopped(FatalFetchError):
    def __init__(self) -> None:
        super().__init__("Stopped — run again to resume.")


def opt(fn: Callable[[], T]) -> T | None:
    """An Instaloader field that may be absent from the metadata shape.

    Instagram's response conversions (e.g. the PR-2706 format) drop fields that used
    to be guaranteed; Instaloader raises KeyError for them. A missing optional field
    is a gap to record, never a crash (KE-026).
    """
    try:
        return fn()
    except (KeyError, TypeError):
        return None


def _rate_limited(e: ConnectionException) -> bool:
    # Instaloader re-raises a 429 as a plain ConnectionException, with the original as its
    # cause. Instagram also phrases some rate limits as a 401 (KE-029).
    return (
        isinstance(e, TooManyRequestsException)
        or isinstance(e.__cause__, TooManyRequestsException)
        or "wait a few minutes" in str(e)
    )


def _buffered(it: Any) -> bool:
    """True when Instaloader already holds the next item, so next() costs no request."""
    try:
        return bool(it._page_index < len(it._data["edges"]))
    except (AttributeError, KeyError, TypeError):
        return False  # internals changed: treat every step as a request, the safe side


class Throttle:
    def __init__(self, on_pause: Callable[[str], None] | None = None) -> None:
        self.requests_made = 0
        self.cancel = threading.Event()
        self._on_pause = on_pause or (lambda msg: None)

    def _sleep(self, seconds: float) -> None:
        if self.cancel.wait(seconds):
            raise Stopped()

    def call(self, fn: Callable[[], T]) -> T:
        if self.requests_made >= REQUEST_CEILING:
            raise RequestCeilingReached()
        self.requests_made += 1
        self._sleep(random.uniform(*SLEEP_RANGE))
        for attempt in range(MAX_RETRIES):
            try:
                return fn()
            except LoginRequiredException as e:
                raise SessionExpired() from e  # fatal, never retried (KE-001)
            except AbortDownloadException as e:
                raise (SessionExpired() if "logged out" in str(e) else AccountFlagged()) from e
            except ConnectionException as e:
                if _rate_limited(e):
                    self._backoff(attempt)
                elif "401 Unauthorized" in str(e):
                    raise SessionExpired() from e
                else:
                    raise
            except httpx.TransportError:  # timeout or dropped connection mid-download
                self._backoff(attempt)
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if code == 401:
                    raise SessionExpired() from e
                if code == 429 or code >= 500:
                    self._backoff(attempt)
                else:
                    raise
        raise FatalFetchError(
            "Instagram kept rate-limiting or dropping the connection after several pauses — "
            "try again later; the run resumes where it left off."
        )

    def _backoff(self, attempt: int) -> None:
        pause = (2**attempt) * 30 * random.uniform(1.0, 1.5)
        log.warning("rate_limited", attempt=attempt, pause_s=round(pause))
        self._on_pause(f"Rate limited or disconnected — pausing {round(pause)}s")
        self._sleep(pause)
        self._on_pause("")

    def pace(self, context: instaloader.InstaloaderContext) -> None:
        """Take over Instaloader's own pacing. After 199 mobile requests it sleeps for up to
        30 minutes, without a word and deaf to Stop (KE-032)."""

        def sleep(seconds: float) -> None:
            if seconds > 15:
                minutes = math.ceil(seconds / 60)
                self._on_pause(f"Pacing requests to protect the account — up to {minutes} min")
            self._sleep(seconds)
            self._on_pause("")

        context._rate_controller.sleep = sleep  # type: ignore[assignment, method-assign]

    def iter(self, iterable: Iterable[T]) -> Iterator[T]:
        """Drive an Instaloader NodeIterator, paying only for the steps that fetch a page.

        Charging every item meant a resume spent its whole request budget skipping posts
        it already had, so a large profile could never finish (KE-030).
        """
        it = iter(iterable)
        while True:
            try:
                yield next(it) if _buffered(it) else self.call(lambda: next(it))
            except StopIteration:
                return

    def pages(self, fetch: Callable[[str | None], tuple[list[T], str | None]]) -> Iterator[T]:
        """Drive a cursor-paged endpoint: one throttled, retryable call per page."""
        cursor: str | None = None
        while True:
            items, following = self.call(partial(fetch, cursor))
            yield from items
            if not items or not following or following == cursor:
                return
            cursor = following


class FetchJob:
    """State machine: IDLE → ENUMERATING → FETCHING → COMPLETE | FAILED | INTERRUPTED."""

    def __init__(
        self,
        loader: instaloader.Instaloader,
        username: str,
        archives_root: Path,
        with_comments: bool = False,
        with_highlights: bool = True,
    ) -> None:
        self.loader = loader
        self.username = username
        self.archive_dir = archives_root / username
        self.media_dir = self.archive_dir / "media"
        self.with_comments = with_comments
        self.with_highlights = with_highlights
        self.status: dict[str, Any] = {"state": "IDLE", "done": 0, "total": 0, "message": ""}
        self.throttle = Throttle(on_pause=lambda m: self.status.__setitem__("message", m))
        self.throttle.pace(loader.context)

    def run(self) -> None:
        try:
            self._run()
        except FatalFetchError as e:
            interrupted = isinstance(e, (RequestCeilingReached, Stopped))
            self.status["state"] = "INTERRUPTED" if interrupted else "FAILED"
            self.status["message"] = str(e)
            log.warning("run_halted", reason=str(e))
        except ProfileNotExistsException:
            self.status["state"] = "FAILED"
            self.status["message"] = f"Instagram has no profile named @{self.username}."
        except ConnectionException as e:
            self.status["state"] = "INTERRUPTED"
            if "403 Forbidden" in str(e):
                # Bot-wall, not a dead session (that's a 401). See KE-025.
                self.status["message"] = (
                    "Instagram blocked the request (403 on graphql). Usual fixes, in order: "
                    "re-import the session with the FULL cookie jar (use 'Import from Firefox', "
                    "or paste the whole cookie string — not just sessionid); wait a few hours "
                    "(IP/account cool-down); and check for an Instaloader update — Instagram "
                    "periodically breaks the library for everyone until it ships a fix (KE-025). "
                    "The run resumes where it left off."
                )
            else:
                self.status["message"] = f"Connection problem — run again to resume. ({e})"
            log.warning("run_halted", reason=str(e))
        except Exception as e:
            # The job thread must never die silently — a stuck FETCHING bar is a lie (KE-026).
            self.status["state"] = "FAILED"
            self.status["message"] = (
                f"Unexpected error ({type(e).__name__}: {e}) — completed posts are safe; "
                "run again to resume from where it stopped."
            )
            log.exception("run_crashed")

    def _run(self) -> None:
        self.status["state"] = "ENUMERATING"
        context = self.loader.context
        profile = self.throttle.call(
            lambda: instaloader.Profile.from_username(context, self.username)
        )
        # Instaloader loads the profile's details on first access — another request.
        if self.throttle.call(lambda: profile.is_private) and not profile.followed_by_viewer:
            raise FatalFetchError(
                f"@{self.username} is private and this session doesn't follow it. "
                "Private profiles are out of scope."
            )
        avatar_url = self.throttle.call(lambda: profile.profile_pic_url)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        progress = Progress(self.archive_dir)

        with httpx.Client(timeout=60, follow_redirects=True) as client:
            avatar = FileRef(local_path="media/avatar.jpg", remote_url=avatar_url)
            self.throttle.call(
                lambda: media.download(client, avatar_url, self.media_dir / "avatar.jpg", None)
            )
            writer = ArchiveWriter(
                archive_dir=self.archive_dir,
                source_url=f"https://instagram.com/{profile.username}",
                options=CaptureOptions(
                    authenticated=True,
                    comments=self.with_comments,
                    highlights=self.with_highlights,
                ),
                profile=Profile(
                    username=profile.username,
                    full_name=profile.full_name,
                    biography=profile.biography,
                    external_url=profile.external_url,
                    followers=profile.followers,
                    following=profile.followees,
                    posts_count=profile.mediacount or 0,
                    is_verified=profile.is_verified,
                    is_private=profile.is_private,
                    avatar=avatar,
                ),
                keep_posts=progress.completed_posts,
                keep_highlights=progress.completed_highlights,
            )
            self.status["state"] = "FETCHING"
            self.status["total"] = profile.mediacount or 0

            # What the archive really holds, not just what progress.json claims: if
            # profile.json was lost, its posts must be captured again.
            captured = {p.shortcode for p in writer.archive.posts}
            for post in self.throttle.iter(self.throttle.call(profile.get_posts)):
                if post.shortcode in captured:
                    self.status["done"] += 1
                    continue
                writer.upsert_post(self._capture_post(client, post))
                progress.mark_post(post.shortcode)  # commit-then-record (KE-004)
                self.status["done"] += 1
                self.status["message"] = ""

            if self.with_highlights:
                self.status["message"] = "Checking highlights…"
                captured = {h.id for h in writer.archive.highlights}
                for hl in self.throttle.pages(
                    partial(mobile.highlights_page, context, profile.userid)
                ):
                    if hl.id in captured:
                        continue
                    # The post bar sits at 100% here — say what's happening (KE-026 adjacent).
                    self.status["message"] = f"Downloading highlight “{hl.title}”…"
                    highlight = self._capture_highlight(client, hl)
                    if not highlight.items:  # not marked done, so the next run retries it
                        log.error("highlight_empty", highlight=hl.id)
                        continue
                    writer.upsert_highlight(highlight)
                    progress.mark_highlight(hl.id)

        writer.finalize()
        self.status["state"] = "COMPLETE"
        self.status["message"] = "Done"

    # -- per-entity capture -------------------------------------------------

    def _post_info(self, post: instaloader.Post) -> mobile.Raw:
        try:
            return self.throttle.call(partial(mobile.post_info, self.loader.context, post.mediaid))
        except (
            BadResponseException,
            QueryReturnedBadRequestException,
            QueryReturnedNotFoundException,
        ):
            # The profile listing holds the same shape with less in it: the media, but no
            # photo music, play count or duration. Better than losing the post.
            log.warning("post_info_unavailable", shortcode=post.shortcode)
            return post._iphone_struct

    def _capture_post(self, client: httpx.Client, post: instaloader.Post) -> Post:
        sc = post.shortcode
        taken = post.date_utc.replace(tzinfo=UTC)
        info = self._post_info(post)
        items = self._capture_media(client, sc, mobile.media_files(info), taken)
        post_type: Literal["image", "carousel", "reel"] = "image"
        if len(items) > 1:
            post_type = "carousel"
        elif items and items[0].kind == "video":
            post_type = "reel"
        return Post(
            shortcode=sc,
            type=post_type,
            taken_at=taken,
            caption=opt(lambda: post.caption),
            likes=opt(lambda: post.likes) or 0,
            views=mobile.play_count(info) if post.is_video else None,
            location=None,
            source_url=f"https://instagram.com/p/{sc}",
            media=items,
            music=self._capture_music(client, sc, info, items),
            comments_captured=self.with_comments,
            comments=self._capture_comments(post.mediaid) if self.with_comments else [],
        )

    def _capture_media(
        self, client: httpx.Client, sc: str, files: list[mobile.MediaFile], taken: datetime
    ) -> list[MediaItem]:
        items: list[MediaItem] = []
        for i, file in enumerate(files, start=1):
            if not file.url:
                # Zero *silent* skips: the gap is logged and visible in the archive.
                log.error("media_url_missing", shortcode=sc, index=i)
                continue
            rel = f"media/{sc}/{i:03d}.{'mp4' if file.is_video else 'jpg'}"
            dest = self.archive_dir / rel
            self.throttle.call(partial(media.download, client, file.url, dest, taken))
            thumb_rel: str | None = None
            if file.cover_url:
                thumb_rel = f"media/{sc}/{i:03d}_cover.jpg"
                cover_dest = self.archive_dir / thumb_rel
                try:
                    self.throttle.call(
                        partial(media.download, client, file.cover_url, cover_dest, taken)
                    )
                except httpx.HTTPError:  # a nice-to-have; the video itself is the record
                    log.warning("cover_download_failed", shortcode=sc, index=i)
                    thumb_rel = None
            log.info(
                "resolution_selected", shortcode=sc, width=file.width, height=file.height
            )  # KE-012 audit
            audio_rel: str | None = None
            if file.is_video and media.extract_audio(dest, dest.with_suffix(".m4a")):
                audio_rel = f"media/{sc}/{i:03d}.m4a"
            items.append(
                MediaItem(
                    kind="video" if file.is_video else "image",
                    local_path=rel,
                    remote_url=file.url,
                    width=file.width,
                    height=file.height,
                    duration=file.duration,
                    audio_local_path=audio_rel,
                    thumbnail_local_path=thumb_rel,
                )
            )
        return items

    def _capture_music(
        self, client: httpx.Client, sc: str, info: mobile.Raw, items: list[MediaItem]
    ) -> Music | None:
        extracted = extract_music(info)
        if extracted is None:
            return None

        # Reels: the audio is already stream-copied out of the mp4.
        audio_rel = next((i.audio_local_path for i in items if i.audio_local_path), None)
        if audio_rel is None and extracted.audio_url:
            # Photos: opportunistic — sometimes there's a URL, sometimes not (KE-009).
            rel = f"media/{sc}/music.m4a"
            try:
                self.throttle.call(
                    partial(
                        media.download, client, extracted.audio_url, self.archive_dir / rel, None
                    )
                )
                audio_rel = rel
            except httpx.HTTPError:
                log.info("music_audio_unavailable", shortcode=sc)
        return Music(
            title=extracted.title,
            artist=extracted.artist,
            audio_id=extracted.audio_id,
            audio_local_path=audio_rel,
            snippet_start_ms=extracted.snippet_start_ms,
            snippet_duration_ms=extracted.snippet_duration_ms,
        )

    def _capture_comments(self, mediaid: int) -> list[Comment]:
        # ponytail: a post is all-or-nothing, so one whose comments need more than a whole
        # session's REQUEST_CEILING (~10k comments) never commits; save the cursor in
        # progress.json if that comes up.
        context = self.loader.context
        comments: list[Comment] = []
        for raw in self.throttle.pages(partial(mobile.comments_page, context, mediaid)):
            replies: list[Comment] = []
            if mobile.has_replies(raw):
                fetch = partial(mobile.replies_page, context, mediaid, raw)
                replies = [mobile.to_comment(r) for r in self.throttle.pages(fetch)]
            comments.append(mobile.to_comment(raw, replies))
            self.status["message"] = f"Reading comments — {len(comments)} so far…"
        return comments

    def _capture_highlight(self, client: httpx.Client, hl: mobile.HighlightRef) -> Highlight:
        cover_rel: str | None = None
        if hl.cover_url:
            cover_rel = f"media/hl/{hl.id}/cover.jpg"
            self.throttle.call(
                partial(media.download, client, hl.cover_url, self.archive_dir / cover_rel, None)
            )
        files = self.throttle.call(partial(mobile.highlight_files, self.loader.context, hl.reel_id))
        items: list[HighlightItem] = []
        for i, file in enumerate(files, start=1):
            if not file.url:
                log.error("media_url_missing", highlight=hl.id, index=i)
                continue
            rel = f"media/hl/{hl.id}/{i:03d}.{'mp4' if file.is_video else 'jpg'}"
            self.throttle.call(
                partial(media.download, client, file.url, self.archive_dir / rel, file.taken_at)
            )
            items.append(
                HighlightItem(
                    kind="video" if file.is_video else "image",
                    local_path=rel,
                    taken_at=file.taken_at,
                    width=file.width,
                    height=file.height,
                    duration=file.duration,
                )
            )
        return Highlight(
            id=hl.id,
            title=hl.title,
            cover=FileRef(local_path=cover_rel, remote_url=hl.cover_url),
            items=items,
        )
