"""The local server's own rules — no network."""

from pathlib import Path

import pytest
from fastapi import HTTPException

from igarchive import launcher


@pytest.fixture(autouse=True)
def archives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "archives"
    (root / "natgeo").mkdir(parents=True)
    (root / "natgeo" / "profile.json").write_text("{}")
    (root / ".session.json").write_text("secret")
    return root


def test_archive_files_are_served() -> None:
    assert launcher.view("natgeo", "profile.json").status_code == 200


@pytest.mark.parametrize(
    ("username", "path"),
    [
        (".", ".session.json"),
        ("..", "archives/.session.json"),
        ("C:", "archives/.session.json"),
        ("natgeo", "../.session.json"),
    ],
)
def test_login_cookies_are_never_served(username: str, path: str) -> None:
    with pytest.raises(HTTPException) as e:
        launcher.view(username, path)
    assert e.value.status_code == 404


@pytest.mark.parametrize("bad", ["https://instagram.com/natgeo", "..", "", "a/b", "a\\b"])
def test_only_a_username_can_be_downloaded(bad: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_loader", object())
    with pytest.raises(HTTPException) as e:
        launcher.start_download(launcher.DownloadRequest(username=bad))
    assert e.value.status_code == 400


def test_buttons_use_the_method_their_route_accepts() -> None:
    # api(path) sends a GET; api(path, body) a POST. Stop and Quit once sent GETs (405).
    page = (launcher.UI_DIR / "control.html").read_text(encoding="utf-8")
    for route in ("cancel", "quit"):
        assert f'api("/api/{route}", {{}})' in page
