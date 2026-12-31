"""The demo sandbox link limit is per user."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from transactions_web.demo import Sandboxes
from transactions_web.models import Link, User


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
