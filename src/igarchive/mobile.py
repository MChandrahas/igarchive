"""Mobile (i.instagram.com) API access — the second quarantine zone, next to music.py (D-006).

Instagram retired the web queries Instaloader uses for highlights (KE-028), and its
profile listing carries no photo-post music, play counts or durations. The mobile API
still serves all of it. Raw response dicts are only picked apart here and in music.py.

One function = one request, so the caller's Throttle can count, pace and retry each.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from instaloader import InstaloaderContext
from instaloader.exceptions import BadResponseException

from .schema import Comment

Raw = dict[str, Any]


@dataclass(frozen=True)
class MediaFile:
    is_video: bool
    url: str | None  # None = Instagram listed the item but exposed no file
    cover_url: str | None  # videos only: the creator-chosen cover
    width: int
    height: int
    duration: float | None
    taken_at: datetime | None


@dataclass(frozen=True)
class HighlightRef:
    reel_id: str  # "highlight:<id>", as the API wants it back
    title: str
    cover_url: str | None

    @property
    def id(self) -> str:
        return self.reel_id.removeprefix("highlight:")


def post_info(context: InstaloaderContext, mediaid: int) -> Raw:
    items = context.get_iphone_json(f"api/v1/media/{mediaid}/info/", {}).get("items")
    if not items:
        raise BadResponseException(f"No media info for {mediaid}.")
    info: Raw = items[0]
    return info


def _largest(versions: list[Raw] | None) -> Raw | None:
    # Never index blindly: the arrays aren't reliably sorted (KE-012).
    return max(
        versions or [],
        key=lambda v: (v.get("width") or 0) * (v.get("height") or 0),
        default=None,
    )


def _media_file(node: Raw) -> MediaFile:
    is_video = node.get("media_type") == 2
    image = _largest((node.get("image_versions2") or {}).get("candidates"))
    # `se=` asks the CDN for an upscaled copy; without it we get the stored file (D-004).
    image_url = re.sub(r"([?&])se=\d+&?", r"\1", image["url"]).rstrip("?&") if image else None
    video = _largest(node.get("video_versions")) if is_video else None
    # A video's original_width is the upload's size, not that of the file being served.
    width, height = (
        (video.get("width"), video.get("height"))
        if video
        else (node.get("original_width"), node.get("original_height"))
    )
    taken_at = node.get("taken_at")
    return MediaFile(
        is_video=is_video,
        url=(video["url"] if video else None) if is_video else image_url,
        cover_url=image_url if is_video else None,
        width=width or 0,
        height=height or 0,
        duration=node.get("video_duration"),
        taken_at=datetime.fromtimestamp(taken_at, UTC) if taken_at else None,
    )


def media_files(info: Raw) -> list[MediaFile]:
    """Every file of a post or story item, in order. A single photo is a list of one (KE-019)."""
    return [_media_file(node) for node in info.get("carousel_media") or [info]]


def play_count(info: Raw) -> int | None:
    count = info.get("play_count")
    return count if count is not None else info.get("view_count")


def highlights_page(
    context: InstaloaderContext, userid: int, cursor: str | None
) -> tuple[list[HighlightRef], str | None]:
    page = context.get_iphone_json(
        f"api/v1/highlights/{userid}/highlights_tray/", {"cursor": cursor} if cursor else {}
    )
    refs = [
        HighlightRef(
            reel_id=h["id"],
            title=h.get("title") or "",
            cover_url=((h.get("cover_media") or {}).get("cropped_image_version") or {}).get("url"),
        )
        for h in page.get("tray") or []
    ]
    return refs, page.get("cursor")


def highlight_files(context: InstaloaderContext, reel_id: str) -> list[MediaFile]:
    page = context.get_iphone_json("api/v1/feed/reels_media/", {"reel_ids": reel_id})
    items = ((page.get("reels") or {}).get(reel_id) or {}).get("items") or []
    return [_media_file(item) for item in items]


def comments_page(
    context: InstaloaderContext, mediaid: int, cursor: str | None
) -> tuple[list[Raw], str | None]:
    page = context.get_iphone_json(
        f"api/v1/media/{mediaid}/comments/",
        {
            "can_support_threading": "true",
            "permalink_enabled": "false",
            **({"min_id": cursor} if cursor else {}),
        },
    )
    return page.get("comments") or [], page.get("next_min_id")


def replies_page(
    context: InstaloaderContext, mediaid: int, comment: Raw, cursor: str | None
) -> tuple[list[Raw], str | None]:
    page = context.get_iphone_json(
        f"api/v1/media/{mediaid}/comments/{comment['pk']}/child_comments/",
        {"max_id": cursor or ""},
    )
    return page.get("child_comments") or [], page.get("next_max_child_cursor")


def has_replies(comment: Raw) -> bool:
    return bool(comment.get("child_comment_count"))


def to_comment(raw: Raw, replies: Sequence[Comment] = ()) -> Comment:
    return Comment(
        username=(raw.get("user") or {}).get("username") or "",
        text=raw.get("text") or "",
        created_at=datetime.fromtimestamp(raw["created_at"], UTC),
        likes=raw.get("comment_like_count") or 0,
        replies=list(replies),
    )
