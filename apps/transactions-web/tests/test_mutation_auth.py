"""Pins throttle and session checks that mutation testing showed were untested."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request
from sqlalchemy.orm import Session

from transactions_web import auth
from transactions_web.models import User

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_failure_window_stays_blocked_once_past_the_limit():
    """``record_failure`` can push a count beyond the limit; it must stay blocked rather than only at the limit."""
    window = auth.FailureWindow[str](limit=2, window=timedelta(minutes=15), clock=lambda: NOW, max_tracked=10)

    for _ in range(3):
        window.add("key")

    assert window.count("key") == 3
    assert window.is_blocked("key")


def test_login_throttle_blocks_after_extra_recorded_failures():
    throttle = auth.LoginThrottle(per_pair=2, per_ip=100, per_username=100, clock=lambda: NOW)

    for _ in range(3):
        throttle.record_failure("alice", "203.0.113.9")

    assert throttle.is_blocked("alice", "203.0.113.9")
    assert throttle.begin_attempt("alice", "203.0.113.9") is None


def test_failure_window_forgets_old_failures_while_newer_ones_are_live():
    now = [NOW]
    window = auth.FailureWindow[str](limit=5, window=timedelta(minutes=15), clock=lambda: now[0], max_tracked=10)
    window.add("key")
    now[0] = NOW + timedelta(minutes=10)
    window.add("key")

    now[0] = NOW + timedelta(minutes=16)

    assert window.count("key") == 1


def _request(session_data: dict[str, Any]) -> Request:
    return cast(Request, SimpleNamespace(session=session_data))


@pytest.fixture
def user(engine) -> User:
    with Session(engine, expire_on_commit=False) as session:
        user = User(username="alice", password_hash="unused", session_version=3)
        session.add(user)
        session.commit()
        return user


@pytest.mark.parametrize("version", [None, 2, 4, "3"])
def test_a_session_whose_version_does_not_match_is_signed_out(engine, user, version):
    data: dict[str, Any] = {"user_id": user.id}
    if version is not None:
        data[auth.SESSION_VERSION_FIELD] = version

    with Session(engine) as session, pytest.raises(auth.LoginRequired):
        auth.get_current_user(_request(data), session)


def test_a_session_with_the_current_version_is_signed_in(engine, user):
    data = {"user_id": user.id, auth.SESSION_VERSION_FIELD: 3}

    with Session(engine) as session:
        assert auth.get_current_user(_request(data), session).id == user.id


def test_default_login_limits():
    throttle = auth.LoginThrottle()

    assert (throttle.pairs.limit, throttle.ips.limit, throttle.usernames.limit) == (10, 50, 200)
    assert throttle.window == timedelta(minutes=15)
    assert throttle.pairs.max_tracked == 10_000


def test_default_registration_limits():
    throttle = auth.RegisterThrottle()

    assert throttle.clients.limit == 10
    assert throttle.window == timedelta(hours=1)
    assert throttle.clients.max_tracked == 10_000


def test_ipv6_clients_are_grouped_by_exactly_a_64():
    assert auth.client_key("2001:db8::1") == "2001:db8::/64"
    assert auth.client_key("2001:db8::1") == auth.client_key("2001:db8::ffff:ffff:ffff:ffff")
    assert auth.client_key("2001:db8::1") != auth.client_key("2001:db8:0:1::1")
