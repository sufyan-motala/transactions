"""Pins login-throttle and session behaviour that mutation testing on 2026-12-17 showed was untested."""

import logging
from datetime import UTC, datetime, timedelta

from starlette.requests import Request

from transactions_web import auth
from transactions_web.models import User


def _flood_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "flood" in r.getMessage()]


def test_no_eviction_warning_when_expired_keys_bring_the_count_back_to_capacity(caplog):
    clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
    window = auth.FailureWindow[str](3, timedelta(minutes=15), lambda: clock["now"], max_tracked=2, name="IP")
    window.add("old")
    clock["now"] += timedelta(minutes=10)
    window.add("live")
    clock["now"] += timedelta(minutes=6)  # "old" has expired, "live" has not

    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        window.add("new")  # Three keys, but dropping the expired one leaves exactly two.

    assert (window.count("live"), window.count("new"), window.count("old")) == (1, 1, 0)
    assert _flood_warnings(caplog) == []


def test_eviction_warning_repeats_once_the_full_interval_has_passed(monkeypatch, caplog):
    ticks = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: ticks[0])
    now = datetime(2026, 1, 1, tzinfo=UTC)
    window = auth.FailureWindow[str](3, timedelta(minutes=15), lambda: now, max_tracked=1, name="IP")

    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        window.add("a")
        window.add("b")  # evicts "a": warns
        ticks[0] += auth.EVICTION_WARNING_INTERVAL - 1
        window.add("c")  # within the interval: silent
        assert len(_flood_warnings(caplog)) == 1
        ticks[0] += 1  # exactly one interval after the first warning
        window.add("d")

    assert len(_flood_warnings(caplog)) == 2


def _request(session: dict) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/login", "headers": [], "session": session})


def test_login_starts_a_fresh_session():
    session = {"user_id": 99, "csrf_token": "old-token", "left_over": "from before login"}
    user = User(id=7, username="alice", password_hash="unused", session_version=3)

    auth.login(_request(session), user)

    assert set(session) == {"user_id", auth.SESSION_VERSION_FIELD, auth.CSRF_FIELD}
    assert (session["user_id"], session[auth.SESSION_VERSION_FIELD]) == (7, 3)
    assert session[auth.CSRF_FIELD] != "old-token"
