"""Syncs do their database work off the event loop, without holding SQLite's write lock longer than needed."""

import asyncio
import threading
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from transactions_core import FetchIssue
from transactions_web import sync as sync_module
from transactions_web.models import Account, Link, Transaction, User

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
TIMEOUT = 10

pytestmark = pytest.mark.anyio


class Gate:
    """Holds ``store_result`` in its thread until released."""

    def __init__(self, monkeypatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.threads: list[int] = []
        real = sync_module.store_result

        def held(*args) -> None:
            self.threads.append(threading.get_ident())
            self.entered.set()
            assert self.release.wait(TIMEOUT)
            real(*args)

        monkeypatch.setattr(sync_module, "store_result", held)

    async def wait_entered(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, TIMEOUT)


@pytest.fixture
def gate(monkeypatch):
    gate = Gate(monkeypatch)
    yield gate
    gate.release.set()


async def test_the_event_loop_runs_while_a_sync_is_stored(
    sync_service, engine, user_id, fake_provider, gate, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    task = asyncio.create_task(sync_service.connect(user_id, "fake", "token"))
    await gate.wait_entered()

    assert not task.done()
    assert gate.threads != [threading.get_ident()]
    gate.release.set()
    await task

    with Session(engine) as session:
        assert session.scalars(select(Transaction.external_id)).all() == ["T1"]


async def test_no_write_of_a_sync_runs_on_the_event_loop(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    """A write on the loop would block it for as long as another writer holds SQLite's lock."""
    writers: set[int] = set()

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.split()[0] in ("INSERT", "UPDATE", "DELETE"):
            writers.add(threading.get_ident())

    event.listen(engine, "before_cursor_execute", record)
    fake_provider.result = make_result(
        [make_transaction("P1", None)], [FetchIssue("con.auth", "Sign in again", connection_id="CON-1")]
    )
    await sync_service.connect(user_id, "fake", "token")
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    await sync_service.sync_link(link_id)  # Looks for missed history and removes P1 too.
    fake_provider.result = RuntimeError("down")
    await sync_service.sync_link(link_id)

    assert len(writers) == 1
    assert threading.get_ident() not in writers


async def test_a_cancelled_sync_finishes_storing_before_it_ends(
    sync_service, engine, user_id, fake_provider, gate, make_result, make_transaction
):
    """Otherwise it would go on without its link's lock, and after shutdown disposed of the engine."""
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    task = asyncio.create_task(sync_service.connect(user_id, "fake", "token"))
    await gate.wait_entered()
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    assert sync_service._locks

    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sync_service._locks == {}
    with Session(engine) as session:
        assert session.scalars(select(Transaction.external_id)).all() == ["T1"]
        assert session.scalars(select(Link)).one().last_synced_at is not None


async def test_database_work_cancelled_while_queued_never_runs():
    started, release = threading.Event(), threading.Event()
    ran: list[bool] = []

    def hold() -> None:
        started.set()
        assert release.wait(TIMEOUT)

    first = asyncio.create_task(sync_module._in_database_thread(hold))
    assert await asyncio.to_thread(started.wait, TIMEOUT)
    second = asyncio.create_task(sync_module._in_database_thread(lambda: ran.append(True)))
    await asyncio.sleep(0)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    await first

    assert ran == []


def test_other_writers_are_not_locked_out_while_transactions_are_compared(
    engine, user_id, monkeypatch, make_result, make_transaction
):
    """Comparing is the slow part, so it must come before the first write."""
    result = make_result([make_transaction("T1", NOW)])
    real = sync_module._transaction_changes

    def compare(*args):
        changes = real(*args)
        with engine.connect() as other:
            other.exec_driver_sql("PRAGMA busy_timeout = 0")
            other.execute(update(User).values(show_pending=False))
            other.commit()
        return changes

    monkeypatch.setattr(sync_module, "_transaction_changes", compare)
    with Session(engine) as session:
        link = Link(user_id=user_id, provider="fake", encrypted_credentials="x")
        session.add(link)
        session.commit()
        sync_module.store_result(session, link, result, NOW)
        session.commit()

    with Session(engine) as session:
        assert session.scalars(select(User.show_pending)).one() is False
        assert session.scalars(select(Transaction.external_id)).all() == ["T1"]


def test_storing_in_batches_keeps_every_row(engine, user_id, monkeypatch, make_result, make_transaction):
    monkeypatch.setattr(sync_module, "WRITE_BATCH", 2)
    with Session(engine) as session:
        link = Link(user_id=user_id, provider="fake", encrypted_credentials="x")
        session.add(link)
        session.commit()
        for amount, count in (("-1.00", 5), ("-2.00", 7)):
            fetched = [make_transaction(f"T{n}", NOW, amount=amount) for n in range(count)]
            sync_module.store_result(session, link, make_result(fetched), NOW)
            session.commit()

    with Session(engine) as session:
        rows = session.scalars(select(Transaction).order_by(Transaction.id)).all()
        assert [row.external_id for row in rows] == [f"T{n}" for n in range(7)]
        assert {row.amount for row in rows} == {Decimal("-2.00")}


def test_a_repeated_transaction_is_stored_once_as_its_last_copy(engine, user_id, make_result, make_transaction):
    copies = [make_transaction("T1", NOW, amount="-1.00"), make_transaction("T1", NOW, amount="-2.00")]
    with Session(engine) as session:
        link = Link(user_id=user_id, provider="fake", encrypted_credentials="x")
        session.add(link)
        session.commit()
        for _ in range(2):  # As a new transaction, then as a stored one.
            sync_module.store_result(session, link, make_result(copies), NOW)
            session.commit()
            assert session.scalars(select(Transaction)).one().amount == Decimal("-2.00")


async def test_a_sync_cancelled_again_still_finishes_storing(
    sync_service, engine, user_id, fake_provider, gate, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    task = asyncio.create_task(sync_service.connect(user_id, "fake", "token"))
    await gate.wait_entered()
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.01)
    assert not task.done()

    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sync_service._locks == {}


def _replace_link(engine) -> None:
    """Disconnect the link, and connect one of another user, which SQLite gives the same id."""
    with Session(engine) as session:
        old = session.scalars(select(Link)).one()
        old_id = old.id
        session.delete(old)
        session.flush()
        bob = User(username="bob", password_hash="unused")
        session.add(bob)
        session.flush()
        link = Link(user_id=bob.id, provider="fake", encrypted_credentials="bob's")
        session.add(link)
        session.commit()
        assert link.id == old_id


@pytest.mark.parametrize("hook", ["fetch", "_transaction_changes"])
async def test_a_sync_is_not_stored_under_another_users_link(
    sync_service, engine, user_id, fake_provider, monkeypatch, caplog, make_result, make_transaction, hook
):
    await sync_service.connect(user_id, "fake", "token")
    fake_provider.result = make_result([make_transaction("ALICE", NOW)])
    target = fake_provider if hook == "fetch" else sync_module
    real = getattr(target, hook)
    fetches = len(fake_provider.fetch_starts)

    async def fetch(*args):
        if len(fake_provider.fetch_starts) == fetches:  # Not on the second request, for the new account.
            _replace_link(engine)
        return await real(*args)

    def compare(*args):
        changes = real(*args)
        _replace_link(engine)
        return changes

    monkeypatch.setattr(target, hook, fetch if hook == "fetch" else compare)
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        assert session.scalars(select(Account)).all() == []
        assert session.scalars(select(Transaction)).all() == []
        link = session.scalars(select(Link)).one()
        assert (link.last_synced_at, link.last_sync_error) == (None, None)
    assert caplog.records == []


async def test_a_failure_to_save_the_outcome_of_a_sync_is_recorded(
    sync_service, engine, user_id, fake_provider, monkeypatch, make_result, make_transaction
):
    await sync_service.connect(user_id, "fake", "token")
    fake_provider.result = make_result([make_transaction("T1", NOW)])

    def fail(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.startswith("UPDATE links") and "last_synced_at" in statement:
            raise RuntimeError("disk full")

    event.listen(engine, "before_cursor_execute", fail)
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        assert session.scalars(select(Link.last_sync_error)).one() == sync_module.UNEXPECTED_ERROR
        assert session.scalars(select(Transaction)).all() == []


async def test_a_link_is_stored_even_if_cancelled_after_claiming_its_token(sync_service, engine, user_id):
    """A setup token works only once, so losing the link would mean getting a new token."""
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        started.set()
        assert release.wait(TIMEOUT)

    first = asyncio.create_task(sync_module._in_database_thread(hold))
    assert await asyncio.to_thread(started.wait, TIMEOUT)
    connecting = asyncio.create_task(sync_service.connect(user_id, "fake", "token"))
    await asyncio.sleep(0.01)
    connecting.cancel()
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    await first

    with Session(engine) as session:
        assert len(session.scalars(select(Link)).all()) == 1
