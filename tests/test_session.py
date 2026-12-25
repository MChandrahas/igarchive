"""Cookie import — no network, no real cookies (KE-025)."""

import sqlite3
from pathlib import Path

import pytest

from igarchive.session import SessionError, _read_cookie_db, parse_pasted_cookies


def test_bare_sessionid() -> None:
    # Instaloader can't log in without ds_user_id; it is the first part of the sessionid.
    assert parse_pasted_cookies(" 42%3Axyz ") == {"sessionid": "42%3Axyz", "ds_user_id": "42"}


def test_header_copied_with_its_name() -> None:
    cookies = parse_pasted_cookies("Cookie: csrftoken=tok; sessionid=42%3Aabc")
    assert cookies["csrftoken"] == "tok"


def test_full_cookie_string() -> None:
    pasted = 'csrftoken=tok; ds_user_id=42; sessionid="42%3Aabc"; mid=m-1'
    cookies = parse_pasted_cookies(pasted)
    assert cookies == {
        "csrftoken": "tok",
        "ds_user_id": "42",
        "sessionid": "42%3Aabc",
        "mid": "m-1",
    }


def test_cookie_string_without_sessionid_rejected() -> None:
    with pytest.raises(SessionError):
        parse_pasted_cookies("csrftoken=tok; mid=m-1")


def test_firefox_login_still_in_the_wal_is_found(tmp_path: Path) -> None:
    # A running Firefox keeps fresh cookies in cookies.sqlite-wal, not in the main file.
    db = tmp_path / "cookies.sqlite"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT)")
    con.execute("INSERT INTO moz_cookies VALUES ('sessionid', 'fake', '.instagram.com')")
    con.commit()
    try:  # connection still open, like Firefox
        assert _read_cookie_db(db) == {"sessionid": "fake"}
    finally:
        con.close()
