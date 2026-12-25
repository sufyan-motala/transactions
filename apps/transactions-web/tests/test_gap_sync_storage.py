"""Sync storage edge cases not covered elsewhere: inconsistent provider results, background loop
resilience, credential redaction for values that are not URLs, and very large syncs."""

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from transactions_core import Account, Connection, FetchResult, ProviderUnavailableError
from transactions_core import Transaction as CoreTransaction
from transactions_web import sync as sync_module
from transactions_web.models import Account as AccountRow
from transactions_web.models import Connection as ConnectionRow
from transactions_web.models import Link, Transaction
from transactions_web.sync import SyncService, run_background_sync

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


def _account(account_id: str = "ACT-1", connection_id: str = "CON-1") -> Account:
    return Account(
        id=account_id,
        connection_id=connection_id,
        name=account_id,
        currency="CAD",
        balance=Decimal("1.00"),
        balance_date=NOW,
    )


def _transaction(transaction_id: str, account_id: str = "ACT-1", connection_id: str = "CON-1") -> CoreTransaction:
    return CoreTransaction(
        id=transaction_id,
        connection_id=connection_id,
        account_id=account_id,
        amount=Decimal("-1.00"),
        description=transaction_id,
        posted_at=NOW - timedelta(days=1),
    )


def _link(engine) -> Link:
    with Session(engine) as session:
        return session.scalars(select(Link)).one()


def _count(engine, table) -> int:
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(table)) or 0


async def test_account_of_an_undescribed_connection_is_kept_under_a_placeholder(
    sync_service, engine, user_id, fake_provider
):
    """A provider naming a connection it never described must not lose that account's data."""
    fake_provider.result = FetchResult(
        connections=[],
        accounts=[_account(connection_id="CON-X")],
        transactions=[_transaction("T1", connection_id="CON-X")],
        issues=[],
    )

    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        connection = session.scalars(select(ConnectionRow)).one()
        account = session.scalars(select(AccountRow)).one()
        transaction = session.scalars(select(Transaction)).one()
    assert (connection.external_id, connection.name) == ("CON-X", "CON-X")
    assert account.connection_id == connection.id
    assert transaction.account_id == account.id
    assert _link(engine).last_sync_error is None

    # Once the provider describes it, the placeholder row is updated rather than duplicated.
    fake_provider.result = FetchResult(
        connections=[Connection(id="CON-X", name="Real Bank")],
        accounts=[_account(connection_id="CON-X")],
        transactions=[_transaction("T1", connection_id="CON-X")],
        issues=[],
    )
    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        connections = session.scalars(select(ConnectionRow)).all()
    assert [(c.id, c.name) for c in connections] == [(connection.id, "Real Bank")]
    assert (_count(engine, AccountRow), _count(engine, Transaction)) == (1, 1)


async def test_transactions_of_an_unreported_account_are_skipped_without_failing_the_sync(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = FetchResult(
        connections=[Connection(id="CON-1", name="Bank")],
        accounts=[_account()],
        transactions=[_transaction("KEPT"), _transaction("ORPHAN", account_id="ACT-MISSING")],
        issues=[],
    )

    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        assert session.scalars(select(Transaction.external_id)).all() == ["KEPT"]
    link = _link(engine)
    assert (link.last_sync_error, link.last_synced_at) == (None, NOW)


async def test_an_account_missing_from_a_result_keeps_its_pending_transactions(
    sync_service, engine, user_id, fake_provider
):
    """Only accounts the provider reported have vanished pending transactions removed."""
    pending = CoreTransaction(
        id="P2",
        connection_id="CON-1",
        account_id="ACT-2",
        amount=Decimal("-3"),
        description="p",
        posted_at=None,
        pending=True,
    )
    fake_provider.result = FetchResult(
        [Connection(id="CON-1", name="Bank")], [_account(), _account("ACT-2")], [_transaction("T1"), pending], []
    )
    await sync_service.connect(user_id, "fake", "token")

    fake_provider.result = FetchResult([Connection(id="CON-1", name="Bank")], [_account()], [_transaction("T1")], [])
    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        assert set(session.scalars(select(Transaction.external_id))) == {"T1", "P2"}


async def test_an_unexpected_crash_syncing_one_link_is_logged_and_the_others_still_sync(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, caplog
):
    await sync_service.connect(user_id, "fake", "first")
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        first, second = session.scalars(select(Link.id).order_by(Link.id)).all()

    original = SyncService.sync_link

    async def crash_first(self, link_id, min_age=timedelta(0)):
        if link_id == first:
            raise RuntimeError("boom")
        return await original(self, link_id, min_age=min_age)

    monkeypatch.setattr(SyncService, "sync_link", crash_first)
    frozen_now.value = NOW + timedelta(days=1)  # past the cooldown and the check for reconnected links
    fake_provider.fetch_starts.clear()

    with caplog.at_level(logging.ERROR, logger=sync_module.__name__):
        assert await sync_service.sync_user(user_id) is True

    assert len(fake_provider.fetch_starts) == 1  # only the second link
    assert any(f"Could not save sync of link {first}" in r.getMessage() for r in caplog.records)
    assert not any(f"link {second}" in r.getMessage() for r in caplog.records)


async def test_background_sync_keeps_running_after_a_failed_pass(monkeypatch, caplog):
    calls: list[timedelta] = []
    finished = asyncio.Event()

    class Service:
        async def sync_due(self, interval: timedelta) -> None:
            calls.append(interval)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            finished.set()

    monkeypatch.setattr(sync_module, "BACKGROUND_CHECK_PERIOD", timedelta(0))
    with caplog.at_level(logging.ERROR, logger=sync_module.__name__):
        task = asyncio.create_task(run_background_sync(Service(), timedelta(hours=1)))  # type: ignore[arg-type]
        await asyncio.wait_for(finished.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert calls[:2] == [timedelta(hours=1), timedelta(hours=1)]
    assert [r.getMessage() for r in caplog.records].count("Background sync failed") == 1


@pytest.mark.parametrize("token", ["https://bridge.example:notaport/x", "s3cr3t-api-key"], ids=["invalid-url", "plain"])
async def test_credentials_that_are_not_valid_urls_are_still_redacted_from_errors(
    sync_service, engine, user_id, fake_provider, monkeypatch, token
):
    await sync_service.connect(user_id, "fake", token)

    async def leak(self, start, end=None):
        raise ProviderUnavailableError(f"Request with {self.credentials['token']} failed")

    monkeypatch.setattr(fake_provider, "fetch", leak)
    await sync_service.sync_link(_link(engine).id)

    error = _link(engine).last_sync_error
    assert error == "Request with *** failed"


def test_secrets_ignores_non_string_values_and_non_dict_credentials():
    assert sync_module._secrets({"a": 1, "b": None, "c": "", "d": ["x"]}) == []
    assert sync_module._secrets(["https://user:pw@host"]) == []
    assert sync_module._secrets({"url": "https://user:pw@host/x", "key": "k"}) == [
        "https://user:pw@host/x",
        "user",
        "pw",
        "k",
    ]


def _sqlite_variable_limit() -> int:
    connection = sqlite3.connect(":memory:")
    try:
        return connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    finally:
        connection.close()


@pytest.mark.skipif(
    _sqlite_variable_limit() > 100_000, reason="this SQLite build allows too many variables to test cheaply"
)
async def test_an_account_with_more_transactions_than_sqlites_variable_limit_still_syncs(
    sync_service, engine, user_id, fake_provider
):
    count = _sqlite_variable_limit()  # plus the account id, one more bound value than allowed
    fake_provider.result = FetchResult(
        [Connection(id="CON-1", name="Bank")], [_account()], [_transaction(f"T{i}") for i in range(count)], []
    )

    await sync_service.connect(user_id, "fake", "token")

    assert _link(engine).last_sync_error is None
    assert _count(engine, Transaction) == count


def _pending(transaction_id: str, account_id: str = "ACT-1") -> CoreTransaction:
    return CoreTransaction(
        id=transaction_id,
        connection_id="CON-1",
        account_id=account_id,
        amount=Decimal("-1.00"),
        description=transaction_id,
        posted_at=None,
        pending=True,
    )


async def test_store_result_removes_vanished_pending_transactions_in_batches(
    sync_service, engine, user_id, fake_provider
):
    """More vanished pending ids than one delete batch are all removed; nothing else is."""
    vanished = [_pending(f"V{i}") for i in range(sync_module.LOOKUP_BATCH * 2 + 1)]
    kept = [_transaction("T1"), _pending("P1"), _pending("P2", account_id="ACT-2")]
    connections = [Connection(id="CON-1", name="Bank")]
    fake_provider.result = FetchResult(connections, [_account(), _account("ACT-2")], kept + vanished, [])
    await sync_service.connect(user_id, "fake", "token")
    assert _count(engine, Transaction) == len(kept) + len(vanished)

    # ACT-2 is absent from the new result, so its pending transaction stays.
    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        sync_module.store_result(
            session, link, FetchResult(connections, [_account()], [_transaction("T1"), _pending("P1")], []), NOW
        )
        session.commit()

    with Session(engine) as session:
        assert set(session.scalars(select(Transaction.external_id))) == {"T1", "P1", "P2"}
