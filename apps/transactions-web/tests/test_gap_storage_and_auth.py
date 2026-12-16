"""Gaps in column types, password checks, throttle keying and the security-header error path."""

import logging
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import bcrypt
import pytest
from sqlalchemy import text
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session

from transactions_web import auth
from transactions_web.db import create_db_engine, run_migrations
from transactions_web.headers import SecurityHeadersMiddleware
from transactions_web.models import Account, Connection, Link, User

# --- Column types ---------------------------------------------------------------------------


def _user(session: Session) -> User:
    user = User(username="alice", password_hash="unused")
    session.add(user)
    session.flush()
    return user


def test_naive_datetimes_are_refused_rather_than_stored_as_if_utc(engine):
    with Session(engine) as session:
        link = Link(user_id=_user(session).id, provider="fake", encrypted_credentials="x")
        link.last_synced_at = datetime(2026, 1, 1)  # noqa: DTZ001 - deliberately naive
        session.add(link)
        with pytest.raises(StatementError, match="Naive datetimes cannot be stored"):
            session.flush()


def test_aware_datetimes_in_other_zones_are_stored_as_the_same_instant_in_utc(engine):
    eastern = timezone(timedelta(hours=-5))
    with Session(engine) as session:
        link = Link(user_id=_user(session).id, provider="fake", encrypted_credentials="x")
        link.last_synced_at = datetime(2025, 12, 31, 22, 30, tzinfo=eastern)
        session.add(link)
        session.commit()
        stored = session.scalar(text("SELECT last_synced_at FROM links"))
        session.expire_all()
        loaded = session.get_one(Link, link.id).last_synced_at

    assert str(stored).startswith("2026-01-01 03:30:00")
    assert loaded == datetime(2026, 1, 1, 3, 30, tzinfo=UTC)
    assert loaded is not None and loaded.tzinfo is UTC


@pytest.mark.parametrize(
    "amount",
    ["0.10", "-0.00", "12345678901234567890.123456789", "1E+3", "-0.000000001", "99999999999999999999999999999.99"],
)
def test_decimals_round_trip_exactly(engine, amount):
    with Session(engine) as session:
        link = Link(user_id=_user(session).id, provider="fake", encrypted_credentials="x")
        session.add(link)
        session.flush()
        connection = Connection(link_id=link.id, external_id="C", name="C")
        session.add(connection)
        session.flush()
        account = Account(
            connection_id=connection.id,
            external_id="A",
            name="A",
            currency="CAD",
            balance=Decimal(amount),
            balance_date=datetime(2026, 1, 1, tzinfo=UTC),
            extra={},
        )
        session.add(account)
        session.commit()
        session.expire_all()
        balance = session.get_one(Account, account.id).balance

    assert isinstance(balance, Decimal)
    assert str(balance) == str(Decimal(amount))  # same digits and exponent, not just numerically equal


def test_in_memory_sqlite_engine_enforces_foreign_keys():
    engine = create_db_engine("sqlite://")
    try:
        run_migrations(engine)
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1
    finally:
        engine.dispose()


# --- Passwords ------------------------------------------------------------------------------


def test_passwords_longer_than_bcrypt_reads_are_rejected_even_if_the_prefix_matches():
    # bcrypt ignores everything past 72 bytes, so without the length check these would match.
    prefix = "p" * auth.MAX_PASSWORD_BYTES
    password_hash = bcrypt.hashpw(prefix.encode(), bcrypt.gensalt(rounds=4)).decode()

    assert auth.verify_password(prefix, password_hash)
    assert not auth.verify_password(prefix + "anything", password_hash)


def test_length_limit_counts_bytes_not_characters():
    password = "é" * 37  # 37 characters, 74 bytes
    password_hash = bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt(rounds=4)).decode()
    assert not auth.verify_password(password, password_hash)


def test_unknown_user_never_verifies():
    assert not auth.verify_password("dummy", None)


# --- Throttle keys --------------------------------------------------------------------------


def test_ipv4_mapped_ipv6_shares_the_ipv4_clients_throttle():
    """Writing the same IPv4 client as ::ffff:a.b.c.d must not give it a fresh allowance."""
    assert auth.client_key("::ffff:203.0.113.7") == auth.client_key("203.0.113.7") == "203.0.113.7"

    throttle = auth.LoginThrottle(per_pair=2, per_ip=100, per_username=100)
    throttle.record_failure("alice", "203.0.113.7")
    throttle.record_failure("alice", "::ffff:203.0.113.7")
    assert throttle.is_blocked("alice", "203.0.113.7")
    assert throttle.is_blocked("alice", "::ffff:cb00:7107")  # the same address in hex form


def test_unparseable_client_addresses_are_used_verbatim():
    assert auth.client_key("testclient") == "testclient"


def test_discarding_an_unknown_failure_is_a_no_op():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    window = auth.FailureWindow[str](3, timedelta(minutes=15), lambda: now, max_tracked=10)
    window.discard("nobody", now)
    window.add("ip", now)
    window.discard("ip", now - timedelta(seconds=1))
    assert window.count("ip") == 1
    window.discard("ip", now)
    assert window.count("ip") == 0
    assert window._failures == {}


def test_expired_keys_make_room_without_evicting_live_ones(caplog):
    clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
    window = auth.FailureWindow[str](3, timedelta(minutes=15), lambda: clock["now"], max_tracked=3, name="IP")
    window.add("old-1")
    window.add("old-2")
    clock["now"] += timedelta(minutes=10)
    window.add("live")
    clock["now"] += timedelta(minutes=6)  # the "old" failures have now expired, "live" has not

    with caplog.at_level(logging.WARNING, logger=auth.__name__):
        window.add("new")

    assert (window.count("live"), window.count("new")) == (1, 1)
    assert not caplog.records


# --- Security headers on errors -------------------------------------------------------------


@pytest.mark.anyio
async def test_error_after_the_response_started_is_reraised_without_a_second_response():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html")]})
        raise RuntimeError("failed mid-stream")

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    middleware = SecurityHeadersMiddleware(app, https=False)
    with pytest.raises(RuntimeError, match="failed mid-stream"):
        await middleware({"type": "http", "method": "GET", "path": "/", "headers": []}, receive, send)

    assert [m["type"] for m in sent] == ["http.response.start"]
    headers = dict(sent[0]["headers"])
    assert headers[b"x-frame-options"] == b"DENY"
    assert headers[b"cache-control"] == b"no-store"
