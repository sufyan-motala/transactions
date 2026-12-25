"""A provider can give a bank a new connection id, as SimpleFIN servers do when they move from protocol v1 to v2."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchIssue, FetchResult
from transactions_core import models as core
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
MONTH = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC), ZoneInfo("UTC"))


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


@pytest.fixture
def before(make_result, make_transaction) -> FetchResult:
    return make_result([make_transaction("T1", NOW - timedelta(days=2), amount="-20.00")])


def _moved(result: FetchResult, connection_id: str = "CON-NEW") -> FetchResult:
    """The same data under another connection id."""
    return replace(
        result,
        connections=[core.Connection(id=connection_id, name="Big Bank - Sam")],
        accounts=[replace(account, connection_id=connection_id) for account in result.accounts],
        transactions=[replace(transaction, connection_id=connection_id) for transaction in result.transactions],
    )


def _stored(engine) -> list[tuple[str, str, bool, bool]]:
    """Every (connection id, account id, connection hidden, account hidden)."""
    with Session(engine) as session:
        rows = session.execute(
            select(Connection.external_id, Account.external_id, Connection.hidden, Account.hidden)
            .outerjoin(Account, Account.connection_id == Connection.id)
            .order_by(Connection.external_id, Account.external_id)
        )
        return [(connection, account, above, own) for connection, account, above, own in rows]


async def _connect(service, engine, user_id) -> int:
    await service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        return session.scalars(select(Link.id)).one()


async def test_an_account_under_a_new_connection_id_is_not_stored_twice(
    sync_service, engine, user_id, fake_provider, before, make_transaction
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        account_id = session.scalars(select(Account.id)).one()

    later = replace(before, transactions=[*before.transactions, make_transaction("T2", NOW, amount="-1.00")])
    fake_provider.result = _moved(later)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", False, False)]
    with Session(engine) as session:
        assert session.scalars(select(Account.id)).one() == account_id
        assert session.scalars(select(Connection.name)).one() == "Big Bank - Sam"
        assert sorted(session.scalars(select(Transaction.external_id))) == ["T1", "T2"]
        assert queries.spent_by_month(session, user_id, *MONTH) == {"October 2026": {"CAD": Decimal("21.00")}}
        assert session.scalars(select(Link.last_sync_error)).one() is None


@pytest.mark.parametrize("hidden", [Connection, Account])
async def test_what_was_hidden_stays_hidden(sync_service, engine, user_id, fake_provider, before, hidden):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(hidden)).one().hidden = True
        session.commit()

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", hidden is Connection, hidden is Account)]


async def test_one_connection_split_into_two(sync_service, engine, user_id, fake_provider, before):
    """Protocol v1 names only the bank, so two logins there were one connection."""
    second = replace(before.accounts[0], id="ACT-2", name="Savings")
    fake_provider.result = replace(before, accounts=[*before.accounts, second])
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    fake_provider.result = replace(
        after,
        connections=[*after.connections, core.Connection(id="CON-NEW-2", name="Big Bank - Kim")],
        accounts=[*after.accounts, replace(second, connection_id="CON-NEW-2")],
    )
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", False, False), ("CON-NEW-2", "ACT-2", False, False)]


async def test_an_account_the_provider_no_longer_returns_keeps_its_connection(
    sync_service, engine, user_id, fake_provider, before
):
    closed = replace(before.accounts[0], id="ACT-CLOSED", name="Closed")
    fake_provider.result = replace(before, accounts=[*before.accounts, closed])
    link_id = await _connect(sync_service, engine, user_id)

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-1", "ACT-CLOSED", False, False), ("CON-NEW", "ACT-1", False, False)]


@pytest.mark.parametrize("difference", ["listed", "has an issue", "other name", "other currency", "ambiguous"])
async def test_accounts_that_may_be_different_stay_apart(
    sync_service, engine, user_id, fake_provider, before, difference
):
    """Account ids need only be unique within a connection."""
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    if difference == "listed":
        after = replace(after, connections=[*before.connections, *after.connections])
    elif difference == "has an issue":
        after = replace(after, issues=[FetchIssue("con.auth", "Sign in again.", connection_id="CON-1")])
    elif difference == "other name":
        after = replace(after, accounts=[replace(after.accounts[0], name="Visa")])
    elif difference == "other currency":
        after = replace(after, accounts=[replace(after.accounts[0], currency="USD")])
    else:
        after = replace(after, accounts=[*after.accounts, replace(after.accounts[0], connection_id="CON-NEW-2")])
    fake_provider.result = after
    await sync_service.sync_link(link_id)

    assert ("CON-1", "ACT-1", False, False) in _stored(engine)
    assert ("CON-NEW", "ACT-1", False, False) in _stored(engine)


async def test_reconnecting_a_revoked_link_when_one_of_its_banks_moved(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    """The hidden bank moved; the other, unchanged, shows that both links reach the same accounts."""
    other = replace(before.accounts[0], id="ACT-2", connection_id="CON-2", name="Visa")
    other_bank = core.Connection(id="CON-2", name="Other Bank")
    first = replace(before, connections=[*before.connections, other_bank], accounts=[*before.accounts, other])
    after = _moved(before)
    second = replace(after, connections=[*after.connections, other_bank], accounts=[*after.accounts, other])

    fake_provider.result = first
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "CON-1")).one().hidden = True
        session.commit()

    async def fetch(self, start, end=None):
        if self.credentials["token"] == "token":
            raise AuthenticationError("Access was revoked.")
        return second

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.connect(user_id, "fake", "second")

    with Session(engine) as session:
        assert session.scalars(select(Link.id)).all() == [link_id]
    assert _stored(engine) == [("CON-2", "ACT-2", False, False), ("CON-NEW", "ACT-1", True, False)]
