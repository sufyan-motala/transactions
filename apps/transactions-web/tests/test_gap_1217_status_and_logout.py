"""Pins sync status and sign-out behaviour that mutation testing on 2026-12-17 showed was untested."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from transactions_web import queries
from transactions_web.models import Link, User

WHEN = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


def test_sync_status_reports_the_most_recent_sync_of_any_link(engine):
    with Session(engine, expire_on_commit=False) as session:
        user = User(username="alice", password_hash="unused")
        session.add(user)
        session.flush()
        for synced in (WHEN - timedelta(hours=2), WHEN, None, WHEN - timedelta(days=1)):
            session.add(Link(user_id=user.id, provider="fake", encrypted_credentials="x", last_synced_at=synced))
        session.commit()

        status = queries.sync_status(session, user.id)

    assert status.has_links
    assert status.last_synced_at == WHEN


def test_logout_clears_the_session_cookie(client, csrf, register):
    register("alice")
    assert "session" in client.cookies

    client.post("/logout", data={"csrf_token": csrf()}, follow_redirects=False)

    assert "session" not in client.cookies
