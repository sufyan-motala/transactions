"""Specification of storing syncs off the event loop: responsive, atomic, and with the same results as before."""

import asyncio
import threading
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import Session

from transactions_core import FetchIssue, FetchResult
from transactions_core import models as core
from transactions_web import sync as sync_module
from transactions_web.app import create_app
from transactions_web.models import Account, Connection, Link, Transaction, User

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
TIMEOUT = 10
READING, WRITING = "SELECT transactions.", "INSERT INTO transactions"
"""Statements only storing runs: comparing with the stored rows, and writing with SQLite's write lock held."""

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


class StatementGate:
    """Blocks the first statement starting with ``prefix``, in whichever thread runs it, until released."""

    def __init__(self, engine, prefix: str) -> None:
        self.prefix = prefix
        self.entered, self.release = threading.Event(), threading.Event()
        event.listen(engine, "before_cursor_execute", self._block)

    def _block(self, conn, cursor, statement, *args) -> None:
        if statement.startswith(self.prefix) and not self.entered.is_set():
            self.entered.set()
            assert self.release.wait(TIMEOUT), "the gate was never released"

    async def wait(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, TIMEOUT)


@contextmanager
def gated(engine, prefix: str) -> Iterator[StatementGate]:
    gate = StatementGate(engine, prefix)
    try:
        yield gate
    finally:
        gate.release.set()


def _add_link(engine, user_id: int, service, token: str = "token") -> int:
    with Session(engine) as session:
        credentials = service._encryptor.encrypt(f'{{"token": "{token}"}}')
        link = Link(user_id=user_id, provider="fake", encrypted_credentials=credentials)
        session.add(link)
        session.commit()
        return link.id


def _rows(engine, model) -> list[dict]:
    with engine.connect() as connection:
        table = model.__table__
        return [dict(row._mapping) for row in connection.execute(select(table).order_by(table.c.id))]


def _data(engine) -> list[list[dict]]:
    return [_rows(engine, model) for model in (Connection, Account, Transaction)]


def _ids(engine) -> list[str]:
    return sorted(row["external_id"] for row in _rows(engine, Transaction))


def _only_link(engine) -> dict:
    (link,) = _rows(engine, Link)
    return link


# 1. The event loop, pages and other writers


@pytest.mark.parametrize(
    ("entry", "prefix"),
    [("connect", WRITING)]  # A first sync has nothing stored to compare with.
    + [(entry, prefix) for entry in ("sync_link", "sync_user", "sync_due") for prefix in (READING, WRITING)],
)
async def test_the_loop_runs_while_storing(
    entry, prefix, sync_service, engine, user_id, fake_provider, clock, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T0", NOW)])
    if entry != "connect":
        await sync_service.connect(user_id, "fake", "token")
        clock.value += timedelta(hours=1)
    links = _rows(engine, Link)
    fake_provider.result = make_result([make_transaction("T0", NOW), make_transaction("T1", NOW)])
    calls = {
        "connect": lambda: sync_service.connect(user_id, "fake", "token"),
        "sync_link": lambda: sync_service.sync_link(links[0]["id"]),
        "sync_user": lambda: sync_service.sync_user(user_id),
        "sync_due": lambda: sync_service.sync_due(timedelta(minutes=30)),
    }

    with gated(engine, prefix) as gate:
        task = asyncio.create_task(calls[entry]())
        await gate.wait()  # Never returns if the store blocks the loop: the gate times out first.
        assert not task.done()
    await task

    assert _ids(engine) == ["T0", "T1"]


@pytest.fixture
def connected(client, csrf, register, fake_provider, make_result, make_transaction):
    """A connected user; the next sync adds NEW. Returns the app's engine."""
    register()
    fake_provider.result = make_result([make_transaction("OLD", NOW)])
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})
    fake_provider.result = make_result([make_transaction("OLD", NOW), make_transaction("NEW", NOW)])
    return client.app.state.engine


@pytest.mark.parametrize("prefix", [READING, WRITING])
def test_pages_load_and_writes_succeed_during_a_sync(client, csrf, connected, prefix):
    token = csrf()
    saving = threading.Event()

    def saw(conn, cursor, statement, *args) -> None:
        if statement.startswith("UPDATE users"):
            saving.set()

    event.listen(connected, "before_cursor_execute", saw)
    preference = {"enabled": "false", "csrf_token": token}
    with ThreadPoolExecutor() as pool, gated(connected, prefix) as gate:
        sync = pool.submit(client.post, "/sync", data={"csrf_token": token})
        assert gate.entered.wait(TIMEOUT)
        for page in ("/", "/settings", "/healthz"):
            assert client.get(page).status_code == 200
        saved = pool.submit(client.post, "/preferences/show_pending", data=preference)
        assert saving.wait(TIMEOUT)
        if prefix == READING:
            assert saved.result(TIMEOUT).status_code == 200  # Not even delayed.
        assert not sync.done()
        gate.release.set()
        assert saved.result(TIMEOUT).status_code == 200
        assert sync.result(TIMEOUT).status_code == 200

    assert _rows(connected, User)[0]["show_pending"] is False
    assert _ids(connected) == ["NEW", "OLD"]


@pytest.mark.parametrize("prefix", [READING, WRITING])
def test_disconnecting_during_a_sync(client, csrf, connected, prefix):
    token = csrf()
    deleting = threading.Event()

    def saw(conn, cursor, statement, *args) -> None:
        if statement.startswith("DELETE FROM links"):
            deleting.set()

    event.listen(connected, "before_cursor_execute", saw)
    url = f"/links/{_only_link(connected)['id']}/delete"
    with ThreadPoolExecutor() as pool, gated(connected, prefix) as gate:
        sync = pool.submit(client.post, "/sync", data={"csrf_token": token})
        assert gate.entered.wait(TIMEOUT)
        deleted = pool.submit(client.post, url, data={"csrf_token": token})
        assert deleting.wait(TIMEOUT)
        if prefix == READING:
            assert deleted.result(TIMEOUT).status_code == 200
        gate.release.set()
        assert deleted.result(TIMEOUT).status_code == 200
        assert sync.result(TIMEOUT).status_code == 200

    assert _rows(connected, Link) == []
    assert _data(connected) == [[], [], []]


# 2. Sessions and concurrency


async def test_concurrent_syncs_of_several_links_never_share_a_session(
    sync_service, engine, user_id, fake_provider, monkeypatch, make_result, make_transaction
):
    used_in: dict[Session, set[int]] = defaultdict(set)

    def record(state) -> None:
        used_in[state.session].add(threading.get_ident())

    async def fetch(self, start, end=None) -> FetchResult:
        await asyncio.sleep(0)
        token = self.credentials["token"]
        return make_result([make_transaction(f"{token}-{n}", NOW) for n in range(3)])

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    links = {_add_link(engine, user_id, sync_service, f"L{n}"): f"L{n}" for n in range(8)}
    event.listen(Session, "do_orm_execute", record)
    try:
        assert await sync_service.sync_user(user_id)
        assert all(await asyncio.gather(*(sync_service.sync_link(link_id) for link_id in [*links, *links])))
    finally:
        event.remove(Session, "do_orm_execute", record)

    assert used_in and all(len(threads) == 1 for threads in used_in.values())
    with Session(engine) as session:
        stored = session.execute(
            select(Connection.link_id, Transaction.external_id)
            .join(Account, Account.connection_id == Connection.id)
            .join(Transaction, Transaction.account_id == Account.id)
        ).all()
    assert sorted(map(tuple, stored)) == sorted((id, f"{token}-{n}") for id, token in links.items() for n in range(3))
    assert all(link["last_synced_at"] == NOW and link["last_sync_error"] is None for link in _rows(engine, Link))
    assert sync_service._locks == {}


async def test_a_second_sync_of_a_link_waits_until_the_first_is_stored(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    link_id = _add_link(engine, user_id, sync_service)
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    with gated(engine, WRITING) as gate:
        first = asyncio.create_task(sync_service.sync_link(link_id))
        await gate.wait()
        second = asyncio.create_task(sync_service.sync_link(link_id))
        cooled = asyncio.create_task(sync_service.sync_link(link_id, min_age=timedelta(minutes=15)))
        await asyncio.sleep(0.05)
        assert len(fake_provider.fetch_starts) == 1
        assert not first.done() and not second.done() and not cooled.done()

    assert await asyncio.gather(first, second, cooled) == [True, True, False]
    assert len(fake_provider.fetch_starts) == 2
    assert _ids(engine) == ["T1"]


async def test_the_cooldown_holds_for_concurrent_callers(sync_service, engine, user_id, fake_provider):
    _add_link(engine, user_id, sync_service)

    results = await asyncio.gather(
        *(sync_service.sync_user(user_id) for _ in range(5)), sync_service.sync_due(timedelta(0))
    )

    assert results[:5].count(True) <= 1
    assert len(fake_provider.fetch_starts) == 1


# 3. One transaction


@pytest.fixture
async def stored(sync_service, engine, user_id, fake_provider, clock, make_result, make_transaction) -> int:
    """A synced link whose next sync adds, changes and deletes a row of every kind it can. Returns its id."""
    fake_provider.result = make_result([make_transaction("T1", NOW), make_transaction("P1", None)])
    await sync_service.connect(user_id, "fake", "token")
    clock.value += timedelta(hours=1)
    base = make_result([make_transaction("T1", NOW, amount="-99.00"), make_transaction("T2", NOW)])
    fake_provider.result = replace(
        base,
        connections=[replace(base.connections[0], name="Renamed"), core.Connection("CON-2", "Second")],
        accounts=[
            replace(base.accounts[0], name="Renamed"),
            replace(base.accounts[0], connection_id="CON-2"),
        ],
    )
    return _only_link(engine)["id"]


@pytest.mark.parametrize(
    "prefix",
    [
        READING,
        "INSERT INTO connections",
        "UPDATE connections",
        "INSERT INTO accounts",
        "UPDATE accounts",
        "INSERT INTO transactions",
        "UPDATE transactions",
        "DELETE FROM transactions",
    ],
)
async def test_a_failure_at_any_statement_rolls_back_and_is_recorded(sync_service, engine, stored, prefix):
    before = _data(engine)
    failed: list[str] = []

    def fail(conn, cursor, statement, *args) -> None:
        if statement.startswith(prefix):
            failed.append(statement)
            raise RuntimeError("disk full")

    event.listen(engine, "before_cursor_execute", fail)
    assert await sync_service.sync_link(stored)
    event.remove(engine, "before_cursor_execute", fail)

    assert failed
    assert _data(engine) == before
    link = _only_link(engine)
    assert link["last_sync_error"] == sync_module.UNEXPECTED_ERROR
    assert link["last_synced_at"] == NOW

    await sync_service.sync_link(stored)
    assert _ids(engine) == ["T1", "T2"]
    assert _only_link(engine)["last_sync_error"] is None


@pytest.mark.parametrize("prefix", [READING, WRITING, "DELETE FROM transactions"])
async def test_a_cancelled_sync_is_whole_and_over_once_its_lock_is_free(sync_service, engine, stored, prefix):
    before = _data(engine)
    with gated(engine, prefix) as gate:
        task = asyncio.create_task(sync_service.sync_link(stored))
        await gate.wait()
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        assert stored in sync_service._locks
        assert _data(engine) == before  # Nothing half done is visible.
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sync_service._locks == {}
    after = _data(engine)
    assert after == before or _ids(engine) == ["T1", "T2"]
    with engine.connect() as connection:  # Nothing holds the write lock any more.
        connection.exec_driver_sql("PRAGMA busy_timeout = 0")
        connection.execute(update(User).values(show_pending=False))
        connection.rollback()


async def test_cancelling_during_the_fetch_stores_nothing(sync_service, engine, stored, fake_provider, monkeypatch):
    before = _data(engine)
    fetching = asyncio.Event()

    async def hang(self, start, end=None) -> FetchResult:
        fetching.set()
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(fake_provider, "fetch", hang)
    task = asyncio.create_task(sync_service.sync_due(timedelta(0)))
    await fetching.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert _data(engine) == before
    assert sync_service._locks == {}


def test_shutdown_waits_for_a_background_sync_before_disposing_of_the_engine(
    settings, fake_provider, monkeypatch, make_result, make_transaction
):
    app = create_app(replace(settings, sync_interval=timedelta(hours=1)))
    engine = app.state.engine
    at_dispose: list[list[str]] = []
    real_dispose = engine.dispose

    def dispose(*args, **kwargs) -> None:
        at_dispose.append(_ids(engine))
        real_dispose(*args, **kwargs)

    monkeypatch.setattr(engine, "dispose", dispose)
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    real_sync_due = sync_module.SyncService.sync_due

    async def add_link_then_sync(self, interval) -> None:
        with Session(engine) as session:
            user = User(username="alice", password_hash="unused")
            session.add(user)
            session.commit()
            user_id = user.id
        _add_link(engine, user_id, self)
        await real_sync_due(self, interval)

    monkeypatch.setattr(sync_module.SyncService, "sync_due", add_link_then_sync)
    with gated(engine, WRITING) as gate:
        with TestClient(app):
            assert gate.entered.wait(TIMEOUT)
            threading.Timer(0.1, gate.release.set).start()  # Shutdown starts meanwhile, and must wait for it.

    assert at_dispose == [["T1"]]


# 4. What is stored


async def test_every_column_is_refreshed_and_identity_is_kept(
    sync_service, engine, user_id, fake_provider, clock, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", None), make_transaction("T2", None)])
    await sync_service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        for model in (Link, Connection, Account):
            session.execute(update(model).values(hidden=True))
        session.commit()
    before = _data(engine)
    assert [row["occurred_at"] for row in before[2]] == [NOW, NOW]  # Undated: when first seen.

    clock.value += timedelta(days=1)
    posted, transacted = NOW - timedelta(days=1), NOW - timedelta(days=2)
    changed = core.Transaction(
        id="T1",
        connection_id="CON-1",
        account_id="ACT-1",
        amount=Decimal("-12345678901234.56"),
        description="New description",
        payee="Payee",
        memo="Memo",
        pending=False,
        posted_at=posted,
        transacted_at=transacted,
        extra={"nested": {"list": [1, None]}},
    )
    still_undated = make_transaction("T2", None, amount="-11.00")
    fake_provider.result = make_result([changed, still_undated])
    link_id = _only_link(engine)["id"]
    await sync_service.sync_link(link_id)

    connections, accounts, (first, second) = _data(engine)
    assert first == {
        "id": before[2][0]["id"],
        "account_id": before[2][0]["account_id"],
        "external_id": "T1",
        "amount": Decimal("-12345678901234.56"),
        "description": "New description",
        "payee": "Payee",
        "memo": "Memo",
        "pending": False,
        "posted_at": posted,
        "transacted_at": transacted,
        "occurred_at": transacted,
        "first_seen_at": NOW,
        "extra": {"nested": {"list": [1, None]}},
    }
    assert second == {**before[2][1], "amount": Decimal("-11.00")}
    assert [connections, accounts] == before[:2]  # Row ids and hidden flags included.
    assert _only_link(engine)["hidden"] is True

    # Values that went away are cleared again, and an undated row falls back to when it was first seen.
    fake_provider.result = make_result([make_transaction("T1", None), still_undated])
    clock.value += timedelta(days=1)
    await sync_service.sync_link(link_id)
    assert _rows(engine, Transaction)[0] == before[2][0]


async def test_only_changed_transactions_are_written(sync_service, engine, user_id, fake_provider, make_result, clock):
    def fetched(changed_amount: str) -> FetchResult:
        def one(n: int, amount: str) -> core.Transaction:
            extra = {"tags": [n]}
            return core.Transaction(f"T{n}", "CON-1", "ACT-1", Decimal(amount), "Shop", NOW, extra=extra)

        return make_result([one(n, changed_amount if n == 7 else "-1.00") for n in range(20)])

    fake_provider.result = fetched("-1.00")
    await sync_service.connect(user_id, "fake", "token")
    written: list[int] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.startswith(("INSERT INTO transactions", "UPDATE transactions", "DELETE FROM transactions")):
            written.append(len(parameters) if executemany else 1)

    event.listen(engine, "before_cursor_execute", record)
    link_id = _only_link(engine)["id"]
    clock.value += timedelta(hours=1)
    await sync_service.sync_link(link_id)
    assert written == []

    fake_provider.result = fetched("-2.00")
    await sync_service.sync_link(link_id)
    assert written == [1]
    assert [row["external_id"] for row in _rows(engine, Transaction) if row["amount"] == Decimal("-2.00")] == ["T7"]


async def test_the_same_external_ids_are_kept_apart(sync_service, engine, user_id, fake_provider, make_result):
    """Across accounts, connections (one of them undescribed) and links; unknown accounts are skipped."""
    keys = [("CON-1", "ACT-1"), ("CON-1", "ACT-2"), ("CON-2", "ACT-1"), ("CON-X", "ACT-1")]
    base = make_result([])

    def fetched(offset: int) -> FetchResult:
        def one(connection_id: str, account_id: str, amount: int) -> core.Transaction:
            return core.Transaction("T1", connection_id, account_id, Decimal(amount), "Shop", NOW)

        stale = [one(*key, -1) for key in keys]  # Repeated below; the last copy wins.
        unknown = [one("CON-1", "ACT-9", 9), one("CON-9", "ACT-1", 9), one("CON-X", "ACT-2", 9)]
        latest = [one(*key, offset + n) for n, key in enumerate(keys)]
        return replace(
            base,
            connections=[core.Connection("CON-1", "One"), core.Connection("CON-2", "Two")],
            accounts=[replace(base.accounts[0], connection_id=c, id=a) for c, a in keys],
            transactions=[*stale, *unknown, *latest],
        )

    links = [_add_link(engine, user_id, sync_service) for _ in range(2)]
    # Each link twice: once inserting, once updating.
    for offset, link_id in ((100, links[0]), (200, links[1]), (300, links[0]), (400, links[1])):
        fake_provider.result = fetched(offset)
        await sync_service.sync_link(link_id)

    with Session(engine) as session:
        rows = session.execute(
            select(Connection.link_id, Connection.external_id, Account.external_id, Transaction.amount)
            .join(Account, Account.connection_id == Connection.id)
            .join(Transaction, Transaction.account_id == Account.id)
        ).all()
        names = session.scalars(select(Connection.name).where(Connection.external_id == "CON-X")).all()
    expected = [
        (link_id, *key, Decimal(offset + n))
        for link_id, offset in zip(links, (300, 400), strict=True)
        for n, key in enumerate(keys)
    ]
    assert sorted(map(tuple, rows)) == sorted(expected)
    assert names == ["CON-X", "CON-X"]


@pytest.mark.parametrize(
    ("scope", "kept"),
    [
        (None, set()),
        ((None, None), {"P1", "P2", "P3"}),
        (("CON-1", None), {"P1", "P2"}),
        (("CON-1", "ACT-2"), {"P2"}),
    ],
)
async def test_vanished_pending_is_removed_unless_an_issue_covers_it(
    scope, kept, sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    base = make_result([make_transaction("POSTED", NOW)])
    keys = {"P1": ("CON-1", "ACT-1"), "P2": ("CON-1", "ACT-2"), "P3": ("CON-2", "ACT-3")}
    base = replace(
        base,
        connections=[core.Connection("CON-1", "One"), core.Connection("CON-2", "Two")],
        accounts=[replace(base.accounts[0], connection_id=c, id=a) for c, a in keys.values()],
    )
    pending = [
        replace(make_transaction(id, None), connection_id=connection, account_id=account)
        for id, (connection, account) in keys.items()
    ]
    fake_provider.result = replace(base, transactions=pending + base.transactions)
    await sync_service.connect(user_id, "fake", "token")

    issues = [FetchIssue("bank.problem", "Problem", *scope)] if scope else []
    fake_provider.result = replace(base, transactions=[], issues=issues)
    await sync_service.sync_link(_only_link(engine)["id"])

    assert set(_ids(engine)) == kept | {"POSTED"}


# 5. Links and users that go away


@pytest.mark.parametrize("model", [Link, User])
@pytest.mark.parametrize("during", ["fetch", "store"])
@pytest.mark.parametrize("first_sync", [True, False])
async def test_a_link_or_user_deleted_during_a_sync(
    model, during, first_sync, sync_service, engine, user_id, fake_provider, monkeypatch, make_result, make_transaction
):
    result = make_result([make_transaction("T1", NOW), make_transaction("P1", None)])
    if not first_sync:
        fake_provider.result = result
        await sync_service.connect(user_id, "fake", "token")
        result = make_result([make_transaction("T1", NOW, amount="-2.00"), make_transaction("T2", NOW)])

    def delete_it() -> None:
        with Session(engine) as session:
            session.execute(delete(model))
            session.commit()

    async def fetch(self, start, end=None) -> FetchResult:
        if during == "fetch":
            delete_it()
        return result

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    if during == "store":
        real = sync_module.store_result

        def store(*args) -> None:
            delete_it()
            real(*args)

        monkeypatch.setattr(sync_module, "store_result", store)
    if first_sync:
        await sync_service.connect(user_id, "fake", "token")
    else:
        await sync_service.sync_link(_only_link(engine)["id"])

    assert _rows(engine, Link) == []
    assert _data(engine) == [[], [], []]
    assert sync_service._locks == {}


# 6. New accounts whose history can't be fetched


async def test_leaving_out_thousands_of_new_accounts_compares_no_accounts(fake_provider, make_result, monkeypatch):
    base = make_result([])
    accounts = [
        replace(base.accounts[0], id=f"ACT-{n}", connection_id=connection)
        for connection in ("CON-1", "CON-2")
        for n in range(3000)
    ]
    new = [replace(account) for account in accounts if account.connection_id == "CON-2" and account.id != "ACT-0"]

    def refuse(*args) -> bool:
        raise AssertionError("accounts are compared with each other")

    monkeypatch.setattr(core.Account, "__eq__", refuse)
    fake_provider.result = RuntimeError("down")
    deadline = asyncio.get_running_loop().time() + 60
    kept = await sync_module._with_initial_history(
        fake_provider({}, None), replace(base, accounts=accounts), new, NOW, deadline, []
    )

    expected = [("CON-1", f"ACT-{n}") for n in range(3000)] + [("CON-2", "ACT-0")]
    assert [(account.connection_id, account.id) for account in kept.accounts] == expected
    assert [(i.connection_id, i.account_id) for i in kept.issues] == [("CON-2", f"ACT-{n}") for n in range(1, 3000)]


async def test_only_the_new_account_is_left_out_and_added_by_a_later_sync(
    sync_service, engine, user_id, fake_provider, monkeypatch, make_result, make_transaction
):
    """The new account shares its external id with a stored one of another connection."""
    base = make_result([make_transaction("T1", NOW)])
    fake_provider.result = base
    await sync_service.connect(user_id, "fake", "token")
    link_id = _only_link(engine)["id"]
    both = replace(
        base,
        connections=[*base.connections, core.Connection("CON-2", "Two")],
        accounts=[*base.accounts, replace(base.accounts[0], connection_id="CON-2")],
        transactions=[make_transaction("T2", NOW), replace(make_transaction("N1", NOW), connection_id="CON-2")],
    )
    answers = [both, RuntimeError("down"), both, both]

    async def fetch(self, start, end=None) -> FetchResult:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.sync_link(link_id)
    assert _ids(engine) == ["T1", "T2"]
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Account)) == 1

    await sync_service.sync_link(link_id)
    assert _ids(engine) == ["N1", "T1", "T2"]
    assert answers == []
