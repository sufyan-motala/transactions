"""Pins sync behaviour that mutation testing on 2026-12-17 showed was untested.

Every field the neutral models carry is stored (and refreshed on the next sync), repeated
ids inside one fetch don't create duplicates, and the catch-up for stored pending
transactions reaches back to the oldest of them by either of its dates.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from transactions_core import Account, Connection, FetchResult
from transactions_core import Transaction as CoreTransaction
from transactions_web import sync as sync_module
from transactions_web.models import Account as AccountRow
from transactions_web.models import Connection as ConnectionRow
from transactions_web.models import Link
from transactions_web.models import Transaction as TransactionRow

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


def _account(account_id: str = "ACT-1", connection_id: str = "CON-1", available: str | None = None, **extra) -> Account:
    return Account(
        id=account_id,
        connection_id=connection_id,
        name=account_id,
        currency="CAD",
        balance=Decimal("10.00"),
        balance_date=NOW,
        available_balance=Decimal(available) if available is not None else None,
        extra=extra,
    )


def _transaction(
    transaction_id: str,
    *,
    account_id: str = "ACT-1",
    connection_id: str = "CON-1",
    posted_at: datetime | None = NOW - timedelta(days=1),
    transacted_at: datetime | None = None,
    pending: bool = False,
    memo: str | None = None,
) -> CoreTransaction:
    return CoreTransaction(
        id=transaction_id,
        connection_id=connection_id,
        account_id=account_id,
        amount=Decimal("-1.00"),
        description=transaction_id,
        posted_at=posted_at,
        transacted_at=transacted_at,
        pending=pending,
        memo=memo,
    )


def _result(connections, accounts, transactions) -> FetchResult:
    return FetchResult(connections=connections, accounts=accounts, transactions=transactions, issues=[])


def _link(engine) -> Link:
    with Session(engine) as session:
        return session.scalars(select(Link)).one()


async def test_connection_institution_details_are_stored_and_refreshed(sync_service, engine, user_id, fake_provider):
    fake_provider.result = _result(
        [Connection(id="CON-1", name="Bank", institution_id="inst-1", institution_url="https://bank.example")],
        [_account()],
        [],
    )
    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        row = session.scalars(select(ConnectionRow)).one()
        assert (row.institution_id, row.institution_url) == ("inst-1", "https://bank.example")

    fake_provider.result = _result(
        [Connection(id="CON-1", name="Bank", institution_id="inst-2", institution_url="https://new.example")],
        [_account()],
        [],
    )
    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        row = session.scalars(select(ConnectionRow)).one()
        assert (row.institution_id, row.institution_url) == ("inst-2", "https://new.example")


async def test_account_available_balance_and_extra_are_stored_and_refreshed(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _result([Connection(id="CON-1", name="Bank")], [_account(available="7.50", org="first")], [])
    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        row = session.scalars(select(AccountRow)).one()
        assert (row.available_balance, row.extra) == (Decimal("7.50"), {"org": "first"})

    fake_provider.result = _result([Connection(id="CON-1", name="Bank")], [_account(available=None, org="second")], [])
    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        row = session.scalars(select(AccountRow)).one()
        assert (row.available_balance, row.extra) == (None, {"org": "second"})


async def test_transaction_memo_is_stored_and_refreshed(sync_service, engine, user_id, fake_provider):
    fake_provider.result = _result(
        [Connection(id="CON-1", name="Bank")], [_account()], [_transaction("T1", memo="first memo")]
    )
    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        assert session.scalars(select(TransactionRow.memo)).one() == "first memo"

    fake_provider.result = _result([Connection(id="CON-1", name="Bank")], [_account()], [_transaction("T1", memo=None)])
    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        assert session.scalars(select(TransactionRow.memo)).one() is None


async def test_accounts_sharing_an_undescribed_connection_share_one_placeholder(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _result(
        [],
        [_account("ACT-1", connection_id="CON-X"), _account("ACT-2", connection_id="CON-X")],
        [
            _transaction("T1", account_id="ACT-1", connection_id="CON-X"),
            _transaction("T2", account_id="ACT-2", connection_id="CON-X"),
        ],
    )

    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        connections = session.scalars(select(ConnectionRow)).all()
        account_connections = set(session.scalars(select(AccountRow.connection_id)).all())
        transactions = session.scalar(select(func.count()).select_from(TransactionRow))
    assert [c.external_id for c in connections] == ["CON-X"]
    assert account_connections == {connections[0].id}
    assert transactions == 2
    assert _link(engine).last_sync_error is None


async def test_a_transaction_repeated_within_one_fetch_is_stored_once(sync_service, engine, user_id, fake_provider):
    first = _transaction("T1", memo="first")
    repeat = _transaction("T1", memo="repeat")
    fake_provider.result = _result([Connection(id="CON-1", name="Bank")], [_account()], [first, repeat])

    await sync_service.connect(user_id, "fake", "token")

    link = _link(engine)
    assert link.last_sync_error is None
    assert link.last_synced_at == NOW
    with Session(engine) as session:
        # The later copy wins, as it would across two syncs.
        assert session.scalars(select(TransactionRow.memo)).all() == ["repeat"]


@pytest.mark.parametrize("date_field", ["posted_at", "transacted_at"])
async def test_catch_up_reaches_the_oldest_of_several_stored_pending_transactions(
    sync_service, engine, user_id, fake_provider, frozen_now, date_field
):
    """With two stored pending transactions, the next fetch reaches back to the older one, not the newer."""
    oldest, newer = NOW - timedelta(days=60), NOW - timedelta(days=30)

    def pending(transaction_id: str, when: datetime) -> CoreTransaction:
        if date_field == "posted_at":
            return _transaction(transaction_id, posted_at=when, pending=True)
        return _transaction(transaction_id, posted_at=None, transacted_at=when, pending=True)

    fake_provider.result = _result(
        [Connection(id="CON-1", name="Bank")], [_account()], [pending("OLD", oldest), pending("NEW", newer)]
    )
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=1)
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == oldest
