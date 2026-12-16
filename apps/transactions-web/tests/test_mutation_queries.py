"""Pins per-user scoping of every query, which mutation testing showed was untested.

The existing tests check that a second user can't see the first user's data. Swapping
``==`` for ``>=`` or ``<=`` on an id passes that one direction, so these use three users
and query as the middle one, whose ids have neighbours on both sides.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from transactions_web import queries
from transactions_web.models import Account, Connection, Link, Transaction, User

WHEN = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
TORONTO = ZoneInfo("America/Toronto")


@dataclass
class Owned:
    user: User
    links: list[Link]
    connections: list[Connection]
    accounts: list[Account]
    transactions: list[Transaction]


@pytest.fixture
def session(engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def owners(session) -> list[Owned]:
    """Three users, each with two links of one connection, account and transaction each."""
    owners = []
    for index, name in enumerate(("first", "middle", "last")):
        user = User(username=name, password_hash="unused")
        session.add(user)
        session.flush()
        owned = Owned(user, [], [], [], [])
        for number in range(2):
            label = f"{name}-{number}"
            link = Link(user_id=user.id, provider="fake", encrypted_credentials="x", last_sync_error=f"error {label}")
            session.add(link)
            session.flush()
            connection = Connection(link_id=link.id, external_id=label, name=label)
            session.add(connection)
            session.flush()
            account = Account(
                connection_id=connection.id,
                external_id=label,
                name=label,
                currency="CAD",
                balance=Decimal(0),
                balance_date=WHEN,
            )
            session.add(account)
            session.flush()
            transaction = Transaction(
                account_id=account.id,
                external_id=label,
                amount=Decimal(f"-{index * 10 + number + 1}"),
                description=label,
                pending=False,
                posted_at=WHEN,
                occurred_at=WHEN,
            )
            session.add(transaction)
            session.flush()
            owned.links.append(link)
            owned.connections.append(connection)
            owned.accounts.append(account)
            owned.transactions.append(transaction)
        owners.append(owned)
    session.commit()
    return owners


def _ids(rows) -> list[int]:
    return sorted(row.id for row in rows)


def test_transaction_page_lists_only_the_users_transactions(session, owners):
    middle = owners[1]

    page = queries.transaction_page(session, middle.user)

    assert _ids(row.transaction for row in page.rows) == _ids(middle.transactions)
    for row in page.rows:
        assert row.account.id == row.transaction.account_id
        assert row.connection.id == row.account.connection_id


def test_spending_counts_only_the_users_transactions(session, owners):
    totals = queries.spent_by_month(
        session, owners[1].user.id, datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC), TORONTO
    )

    assert totals == {"October 2026": {"CAD": Decimal("23")}}


def test_links_and_sync_status_are_the_users_own(session, owners):
    middle = owners[1]

    assert _ids(queries.links(session, middle.user.id)) == _ids(middle.links)
    assert sorted(queries.sync_status(session, middle.user.id).problems) == ["error middle-0", "error middle-1"]


@pytest.mark.parametrize("which", [0, 1])
def test_link_summaries_for_one_link_return_only_that_link(session, owners, which):
    middle = owners[1]
    link = middle.links[which]

    [summary] = queries.link_summaries(session, middle.user.id, link.id)

    assert summary.link.id == link.id
    assert [c.connection.id for c in summary.connections] == [middle.connections[which].id]


def test_link_summaries_of_someone_elses_link_are_empty(session, owners):
    for other in (owners[0], owners[2]):
        for link in other.links:
            assert queries.link_summaries(session, owners[1].user.id, link.id) == []


@pytest.mark.parametrize(
    ("lookup", "kind"),
    [
        (queries.owned_link, "links"),
        (queries.owned_connection, "connections"),
        (queries.owned_account, "accounts"),
        (queries.owned_transaction, "transactions"),
    ],
)
def test_owned_lookups_return_exactly_the_requested_own_record(session, owners, lookup, kind):
    middle = owners[1]
    for owner in owners:
        for record in getattr(owner, kind):
            found = lookup(session, middle.user.id, record.id)
            if owner is middle:
                assert found is not None and found.id == record.id
            else:
                assert found is None, f"user {middle.user.id} could read {kind} {record.id} of user {owner.user.id}"
