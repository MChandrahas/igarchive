"""The crawl loop: pacing, error mapping, resume. Fakes only, never the live API."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from instaloader.exceptions import (
    AbortDownloadException,
    ConnectionException,
    TooManyRequestsException,
)

from igarchive import fetcher
from igarchive.fetcher import FetchJob, SessionExpired, Stopped, Throttle, opt
from igarchive.schema import Archive


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetcher, "SLEEP_RANGE", (0, 0))
    monkeypatch.setattr(fetcher.random, "uniform", lambda a, b: 0)


def _raiser(*errors: Exception | None) -> Callable[[], str]:
    """Raise each error in turn; None means succeed."""
    queue = list(errors)

    def fn() -> str:
        e = queue.pop(0)
        if e is not None:
            raise e
        return "ok"

    return fn


def _wrapped_429() -> ConnectionException:
    e = ConnectionException("JSON Query to api/graphql: 429 Too Many Requests")
    e.__cause__ = TooManyRequestsException("429 Too Many Requests")
    return e


def test_opt_treats_a_missing_field_as_a_gap() -> None:
    # KE-026: missing metadata fields are gaps, never crashes.
    assert opt(lambda: 21.7) == 21.7
    assert opt(lambda: {}["video_duration"]) is None
    assert opt(lambda: dict(None)["x"]) is None  # type: ignore[call-overload]


def test_rate_limits_are_retried_however_they_are_phrased() -> None:
    soft = ConnectionException('401 Unauthorized - "fail", "Please wait a few minutes"')
    assert Throttle().call(_raiser(_wrapped_429(), soft, None)) == "ok"


@pytest.mark.parametrize(
    "error",
    [
        ConnectionException("JSON Query to x: 401 Unauthorized when accessing y"),
        AbortDownloadException("Redirected to login page. You've been logged out, please wait"),
    ],
)
def test_dead_session_is_reported_as_one(error: Exception) -> None:
    with pytest.raises(SessionExpired):
        Throttle().call(_raiser(error))


def test_stop_interrupts_the_next_request() -> None:
    throttle = Throttle()
    throttle.cancel.set()
    with pytest.raises(Stopped):
        throttle.call(lambda: "never")


def test_stop_works_during_instaloaders_own_long_sleep() -> None:
    said: list[str] = []
    throttle, context = Throttle(on_pause=said.append), _Context()
    throttle.pace(context)  # type: ignore[arg-type]
    throttle.cancel.set()
    with pytest.raises(Stopped):
        context._rate_controller.sleep(1800)
    assert "30 min" in said[0]


class _Listing:
    """Behaves like Instaloader's NodeIterator: one request per page of two."""

    def __init__(self, posts: list[Any]) -> None:
        self.pages = [posts[i : i + 2] for i in range(0, len(posts), 2)]
        self._data: dict[str, Any] = {"edges": self.pages.pop(0)}
        self._page_index = 0

    def __iter__(self) -> "_Listing":
        return self

    def __next__(self) -> Any:
        if self._page_index == len(self._data["edges"]):
            if not self.pages:
                raise StopIteration
            self._data, self._page_index = {"edges": self.pages.pop(0)}, 0
        self._page_index += 1
        return self._data["edges"][self._page_index - 1]


class _Context:
    """Answers the mobile API from fixtures and records what was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self._rate_controller = SimpleNamespace(sleep=None)

    def get_iphone_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        self.asked.append(path)
        photo = {
            "media_type": 1,
            "taken_at": 1_700_000_000,
            "original_width": 1080,
            "original_height": 1350,
            "image_versions2": {"candidates": [{"width": 1, "height": 1, "url": "https://cdn/p"}]},
        }
        user = {"username": "fan"}
        if path.endswith("/info/"):
            music = {"music_info": {"music_asset_info": {"title": "Song", "display_artist": "X"}}}
            return {"items": [{**photo, "music_metadata": music}]}
        if path.endswith("/child_comments/"):
            return {"child_comments": [{"text": "re", "created_at": 2, "user": user}]}
        if path.endswith("/comments/"):
            if "min_id" in params:
                return {"comments": [{"pk": 2, "text": "b", "created_at": 1, "user": user}]}
            first = {"pk": 1, "text": "a", "created_at": 1, "user": user, "child_comment_count": 1}
            return {"comments": [first], "next_min_id": "more"}
        if path.endswith("/highlights_tray/"):
            return {"tray": [{"id": "highlight:7", "title": "Trip"}]}
        return {"reels": {"highlight:7": {"items": [photo]}}}


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], tuple[FetchJob, _Context]]:
    posts = [
        SimpleNamespace(
            shortcode=f"P{i}",
            mediaid=i,
            date_utc=datetime(2026, 1, 1 + i),  # naive, like Instaloader's
            caption="hi",
            likes=5,
            is_video=False,
        )
        for i in range(5)
    ]
    profile = SimpleNamespace(
        username="someone", full_name="S", biography="", external_url=None, followers=1,
        followees=1, mediacount=5, is_verified=False, is_private=False, followed_by_viewer=False,
        profile_pic_url="https://cdn/a", userid=9, get_posts=lambda: _Listing(posts),
    )  # fmt: skip
    monkeypatch.setattr(fetcher.instaloader.Profile, "from_username", lambda ctx, name: profile)

    def fake_download(client: Any, url: str, dest: Path, taken: Any) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")

    monkeypatch.setattr(fetcher.media, "download", fake_download)

    def start() -> tuple[FetchJob, _Context]:
        context = _Context()
        loader: Any = SimpleNamespace(context=context)
        job = FetchJob(loader, "someone", tmp_path, with_comments=True)
        job.run()
        return job, context

    return start


def _archive(root: Path) -> Archive:
    return Archive.model_validate_json((root / "someone" / "profile.json").read_text("utf-8"))


def test_full_run_captures_everything(run: Any, tmp_path: Path) -> None:
    job, _ = run()
    assert job.status["state"] == "COMPLETE", job.status
    archive = _archive(tmp_path)
    assert [p.shortcode for p in archive.posts] == ["P4", "P3", "P2", "P1", "P0"]
    post = archive.posts[0]
    assert post.music is not None and post.music.title == "Song"
    assert [(c.text, [r.text for r in c.replies]) for c in post.comments] == [
        ("a", ["re"]),
        ("b", []),
    ]
    [highlight] = archive.highlights
    assert highlight.id == "7"
    assert highlight.items[0].taken_at == datetime.fromtimestamp(1_700_000_000, UTC)
    # Songs without a file are counted from the archive itself, so a resume can't reset it.
    assert archive.capture_stats.audio_files_missing == 5


def test_resume_only_pays_for_listing_pages(run: Any, tmp_path: Path) -> None:
    run()
    job, context = run()
    assert job.status["state"] == "COMPLETE" and job.status["done"] == 5
    assert not [p for p in context.asked if "/media/" in p]  # nothing is fetched twice
    # profile, details, avatar url + file, 1st page, 2 more pages, end of list, highlights
    assert job.throttle.requests_made == 9
    assert _archive(tmp_path).capture_stats.audio_files_missing == 5


def test_lost_profile_json_is_captured_again(run: Any, tmp_path: Path) -> None:
    run()
    (tmp_path / "someone" / "profile.json").unlink()  # progress.json still says "done"
    run()
    archive = _archive(tmp_path)
    assert len(archive.posts) == 5 and len(archive.highlights) == 1
