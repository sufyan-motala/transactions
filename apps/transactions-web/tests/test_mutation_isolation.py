"""Ownership filters that only matter when two users hold matching data."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.demo import Sandboxes
from transactions_web.models import Link, User
from transactions_web.sync import SyncService


def test_connecting_never_takes_over_another_users_revoked_link(
    client, csrf, register, fake_provider, make_result, make_transaction, monkeypatch
):
    async def revoked(*args):
        return True

    monkeypatch.setattr(SyncService, "_is_revoked", revoked)
    fake_provider.result = make_result([make_transaction("T1", datetime(2026, 10, 15, tzinfo=UTC))])
    for username in ("alice", "bob"):
        register(username)
        client.post("/connect/fake", data={"token": f"{username}-token", "csrf_token": csrf()})

    with Session(client.app.state.engine) as session:
        owners = session.scalars(select(User.username).join(Link).order_by(User.username)).all()
    assert owners == ["alice", "bob"]


def test_demo_link_limit_counts_only_the_users_links(engine, user_id):
    sandboxes = Sandboxes(engine)
    sandboxes.max_links = 1
    with Session(engine) as session:
        other = User(username="bob", password_hash="unused")
        session.add(other)
        session.flush()
        session.add(Link(user_id=other.id, provider="fake", encrypted_credentials="x", created_at=datetime.now(UTC)))
        session.commit()
        other_id = other.id

    assert sandboxes.at_link_limit(other_id)
    assert not sandboxes.at_link_limit(user_id)
