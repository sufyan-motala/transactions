import asyncio
import json
import logging
import tracemalloc
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session

from transactions_core import (
    INVALID_DATA_CODE,
    PARTIAL_FETCH_CODE,
    AuthenticationError,
    FetchIssue,
    FetchResult,
    ProviderUnavailableError,
)
from transactions_core.security import Encryptor
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction, User
from transactions_web.sync import INITIAL_HISTORY, OVERLAP

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    """Lets tests move time forward by assigning ``frozen_now.value``."""

    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


def _transactions(engine) -> dict[str, Transaction]:
    with Session(engine) as session:
        return {t.external_id: t for t in session.scalars(select(Transaction))}


def _link(engine) -> Link:
    with Session(engine) as session:
        return session.scalars(select(Link)).one()


async def test_connect_stores_encrypted_credentials_and_initial_history(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result(
        [make_transaction("T1", NOW - timedelta(days=2), payee="Coffee Shop", extra={"category": "food"})]
    )

    await sync_service.connect(user_id, "fake", "my-secret-token")

    link = _link(engine)
    assert link.provider == "fake"
    assert "my-secret-token" not in link.encrypted_credentials
    assert link.last_synced_at == NOW
    assert link.last_sync_error is None
    assert fake_provider.fetch_starts == [NOW - INITIAL_HISTORY]
    assert fake_provider.fetch_ends == [NOW]

    with Session(engine) as session:
        connection = session.scalars(select(Connection)).one()
        account = session.scalars(select(Account)).one()
    assert connection.name == "Big Bank"
    assert (account.name, account.currency, account.balance) == ("Chequing", "CAD", Decimal("1500.25"))

    transaction = _transactions(engine)["T1"]
    assert transaction.amount == Decimal("-10.00")
    assert transaction.payee == "Coffee Shop"
    assert transaction.extra == {"category": "food"}
    assert transaction.occurred_at == NOW - timedelta(days=2)
    assert transaction.occurred_at.tzinfo is UTC


async def test_resync_keeps_history_outside_the_window(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    old = make_transaction("OLD", NOW - timedelta(days=60))
    recent = make_transaction("RECENT", NOW - timedelta(days=1))
    fake_provider.result = make_result([old, recent])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=1)
    fake_provider.result = make_result([recent])
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == NOW - OVERLAP
    assert set(_transactions(engine)) == {"OLD", "RECENT"}


async def test_resync_updates_transactions_in_place(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", None, amount="-10.00")])
    await sync_service.connect(user_id, "fake", "token")
    first_seen = _transactions(engine)["T1"]

    posted = NOW - timedelta(hours=1)
    fake_provider.result = make_result([make_transaction("T1", posted, amount="-12.50")])
    await sync_service.sync_link(_link(engine).id)

    updated = _transactions(engine)["T1"]
    assert updated.id == first_seen.id
    assert (updated.pending, updated.amount, updated.posted_at) == (False, Decimal("-12.50"), posted)


async def test_pending_without_date_is_ordered_by_first_seen(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("P1", None)])

    await sync_service.connect(user_id, "fake", "token")

    pending = _transactions(engine)["P1"]
    assert pending.pending is True
    assert pending.occurred_at == pending.first_seen_at == NOW


async def test_deletes_pending_transactions_that_vanish(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    posted = make_transaction("POSTED", NOW - timedelta(days=1))
    fake_provider.result = make_result([posted, make_transaction("PENDING", None)])
    await sync_service.connect(user_id, "fake", "token")

    fake_provider.result = make_result([posted])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"POSTED"}


async def test_refetches_back_to_the_oldest_pending_transaction(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    # Providers return only transactions dated inside the requested window, so a pending one dated before the
    # usual re-sync start must still be asked about, or it would be deleted as vanished while still pending.
    before_window = NOW - OVERLAP - timedelta(days=5)
    old_posted = replace(make_transaction("OLD-PENDING-POSTED", before_window), pending=True)
    old_transacted = make_transaction("OLD-PENDING-TRANSACTED", None, transacted_at=before_window - timedelta(days=1))
    in_window = replace(make_transaction("NEW-PENDING", NOW - timedelta(days=2)), pending=True)
    fake_provider.result = make_result([old_posted, old_transacted, in_window])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=1)
    fake_provider.result = make_result([old_posted, old_transacted])
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == before_window - timedelta(days=1)
    assert set(_transactions(engine)) == {"OLD-PENDING-POSTED", "OLD-PENDING-TRANSACTED"}


async def test_pending_transactions_widen_the_window_at_most_to_the_initial_history(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    # Connected before the pending row was this old: the first sync can't fetch past INITIAL_HISTORY.
    ancient = NOW - INITIAL_HISTORY + timedelta(days=1)
    fake_provider.result = make_result([replace(make_transaction("ANCIENT-PENDING", ancient), pending=True)])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=30)
    fake_provider.result = make_result([])
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == frozen_now.value - INITIAL_HISTORY
    assert _transactions(engine) == {}


async def test_posted_transactions_do_not_widen_the_window(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("OLD-POSTED", NOW - timedelta(days=60))])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=1)
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == NOW - OVERLAP


async def test_keeps_pending_transactions_when_account_reports_an_issue(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("PENDING", None)])
    await sync_service.connect(user_id, "fake", "token")

    issue = FetchIssue(code="act.missingdata", message="Incomplete data", account_id="ACT-1")
    fake_provider.result = make_result([], issues=[issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"PENDING"}
    assert _link(engine).sync_issues == ["Incomplete data"]


async def test_records_provider_errors_and_keeps_data(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = AuthenticationError("Access was revoked.")
    await sync_service.sync_link(_link(engine).id)

    link = _link(engine)
    assert link.last_sync_error == "Access was revoked."
    assert link.last_sync_attempt_at == NOW + timedelta(hours=1)
    assert link.last_synced_at == NOW
    assert set(_transactions(engine)) == {"T1"}

    fake_provider.result = make_result([])
    await sync_service.sync_link(link.id)
    assert _link(engine).last_sync_error is None


async def test_records_unexpected_errors_without_details(sync_service, engine, user_id, fake_provider):
    fake_provider.result = RuntimeError("internal detail")

    await sync_service.connect(user_id, "fake", "token")

    assert _link(engine).last_sync_error == "An unexpected error occurred while syncing."


async def test_undecryptable_credentials_are_recorded_and_keep_data(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        session.scalars(select(Link)).one().encrypted_credentials = "not a valid token"
        session.commit()
    fetches = len(fake_provider.fetch_starts)

    frozen_now.value = NOW + timedelta(hours=1)
    assert await sync_service.sync_link(_link(engine).id) is True

    link = _link(engine)
    assert link.last_sync_error == "Stored credentials could not be decrypted; SECRET_KEY may have changed. Reconnect."
    assert "not a valid token" not in link.last_sync_error
    assert link.last_sync_attempt_at == NOW + timedelta(hours=1)
    assert link.last_synced_at == NOW
    assert set(_transactions(engine)) == {"T1"}
    assert len(fake_provider.fetch_starts) == fetches


@pytest.mark.parametrize("sync_all", ["sync_user", "sync_due"])
async def test_credentials_from_another_key_fail_alone_and_leak_nothing(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, caplog, sync_all
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")
    healthy_id = _link(engine).id
    # As if SECRET_KEY changed after this link was connected.
    secret = "https://user:rotated-password@bank.example/simplefin"
    with Session(engine) as session:
        stale = Link(
            user_id=user_id,
            provider="fake",
            encrypted_credentials=Encryptor.from_secret("a-different-secret-key-also-long").encrypt(
                json.dumps({"token": secret})
            ),
        )
        session.add(stale)
        session.commit()
        stale_id = stale.id
    fetches = len(fake_provider.fetch_starts)

    later = NOW + timedelta(hours=1)
    frozen_now.value = later
    fake_provider.result = make_result([make_transaction("T1", NOW), make_transaction("T2", later)])
    with caplog.at_level(logging.DEBUG):
        if sync_all == "sync_user":
            assert await sync_service.sync_user(user_id) is True
        else:
            await sync_service.sync_due(timedelta(minutes=30))

    with Session(engine) as session:
        healthy, stale = session.get_one(Link, healthy_id), session.get_one(Link, stale_id)
    assert (healthy.last_synced_at, healthy.last_sync_error) == (later, None)
    assert set(_transactions(engine)) == {"T1", "T2"}
    assert len(fake_provider.fetch_starts) == fetches + 1
    assert stale.last_sync_error == "Stored credentials could not be decrypted; SECRET_KEY may have changed. Reconnect."
    assert stale.last_sync_attempt_at == later
    assert stale.last_synced_at is None
    assert "rotated-password" not in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_sync_user_respects_cooldown(sync_service, user_id, fake_provider, frozen_now):
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(minutes=5)
    await sync_service.sync_user(user_id)
    assert len(fake_provider.fetch_starts) == 1

    frozen_now.value = NOW + timedelta(minutes=20)
    await sync_service.sync_user(user_id)
    assert len(fake_provider.fetch_starts) == 2


async def test_sync_due_only_syncs_stale_links(sync_service, user_id, fake_provider, frozen_now):
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(hours=1)
    await sync_service.sync_due(timedelta(hours=6))
    assert len(fake_provider.fetch_starts) == 1

    frozen_now.value = NOW + timedelta(hours=7)
    await sync_service.sync_due(timedelta(hours=6))
    assert len(fake_provider.fetch_starts) == 2


@pytest.fixture
def other_user_id(engine, user_id) -> int:
    with Session(engine) as session:
        user = User(username="bob", password_hash="unused")
        session.add(user)
        session.commit()
        return user.id


async def test_sync_due_syncs_a_few_links_at_a_time(
    sync_service, engine, user_id, other_user_id, fake_provider, monkeypatch
):
    with Session(engine) as session:
        for number in range(10):
            credentials = sync_service._encryptor.encrypt(json.dumps({"token": str(number)}))
            created = NOW - timedelta(days=30)  # Not just connected, which would add reconnect checks.
            owner = [user_id, other_user_id][number % 2]
            session.add(Link(user_id=owner, provider="fake", encrypted_credentials=credentials, created_at=created))
        session.commit()
    fetches: list[asyncio.Event] = []  # One per fetch started, which lasts until it is set.

    async def fetch(self, start, end=None):
        release = asyncio.Event()
        fetches.append(release)
        await release.wait()
        return fake_provider.result

    async def started(count):
        async with asyncio.timeout(5):
            while len(fetches) < count:
                await asyncio.sleep(0.001)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    syncing = asyncio.create_task(sync_service.sync_due(timedelta(minutes=30)))
    try:
        await started(4)
        await asyncio.sleep(0.2)  # Time for any more to start.
        assert len(fetches) == 4

        # The first stays slow, while the other slots work through the rest.
        for number in range(1, 10):
            await started(min(number + 3, 10))
            assert len(fetches) == min(number + 3, 10)  # Never more than the slow one and three others.
            fetches[number].set()
        assert not syncing.done()
        fetches[0].set()
        async with asyncio.timeout(5):
            await syncing
    finally:
        syncing.cancel()

    with Session(engine) as session:
        assert [link.last_synced_at for link in session.scalars(select(Link))] == [NOW] * 10


@pytest.fixture
def hanging_fetches(fake_provider, monkeypatch):
    """Makes links whose token starts with "hung" hang until they time out. Lists the tokens fetched, in order."""
    tokens: list[str] = []

    async def fetch(self, start, end=None):
        tokens.append(self._credentials["token"])
        if tokens[-1].startswith("hung"):
            await asyncio.Event().wait()
        return fake_provider.result

    monkeypatch.setattr(
        fake_provider, "__init__", lambda self, credentials, _: setattr(self, "_credentials", credentials)
    )
    monkeypatch.setattr(fake_provider, "fetch", fetch)
    return tokens


def _add_links(sync_service, engine, user_id, tokens, error=None):
    with Session(engine) as session:
        for token in tokens:
            session.add(
                Link(
                    user_id=user_id,
                    provider="fake",
                    encrypted_credentials=sync_service._encryptor.encrypt(json.dumps({"token": token})),
                    created_at=NOW - timedelta(days=30),
                    last_sync_attempt_at=NOW - timedelta(minutes=40),
                    last_sync_error=error,
                )
            )
        session.commit()


@pytest.mark.parametrize("hung_error", [None, "It took too long."], ids=["newly hung", "hung before"])
@pytest.mark.parametrize("healthy_error", [None, "It failed once."], ids=["healthy", "recovered"])
async def test_hanging_links_do_not_hold_up_another_users(
    sync_service, engine, user_id, other_user_id, hanging_fetches, hung_error, healthy_error
):
    _add_links(sync_service, engine, user_id, [f"hung {number}" for number in range(10)], hung_error)
    _add_links(sync_service, engine, other_user_id, ["healthy"], healthy_error)

    syncing = asyncio.create_task(sync_service.sync_due(timedelta(minutes=30)))
    try:
        async with asyncio.timeout(5):  # Far less than it takes a hung link to time out.
            while "healthy" not in hanging_fetches:
                await asyncio.sleep(0.001)
    finally:
        syncing.cancel()


async def test_links_that_failed_last_time_are_synced_last(
    sync_service, engine, user_id, other_user_id, hanging_fetches
):
    _add_links(sync_service, engine, user_id, [f"hung {number}" for number in range(10)], "It took too long.")
    _add_links(sync_service, engine, other_user_id, [f"healthy {number}" for number in range(10)])

    syncing = asyncio.create_task(sync_service.sync_due(timedelta(minutes=30)))
    try:
        async with asyncio.timeout(5):
            while len(hanging_fetches) < 13:
                await asyncio.sleep(0.001)
        # One hung link starts early, in the slot that the other user may not take.
        assert sum(token.startswith("hung") for token in hanging_fetches[:11]) == 1
    finally:
        syncing.cancel()


async def test_a_failed_link_is_not_kept_waiting_by_a_steady_queue_of_others(
    sync_service, engine, user_id, other_user_id, frozen_now, hanging_fetches, monkeypatch
):
    monkeypatch.setattr(sync_module, "BACKGROUND_CHECK_PERIOD", timedelta(seconds=0.2))
    monkeypatch.setattr(sync_module, "FETCH_TIMEOUT", timedelta(seconds=0.3))  # So each pass only syncs four links.
    with Session(engine) as session:
        user = User(username="carol", password_hash="unused")
        session.add(user)
        session.commit()
        _add_links(sync_service, engine, user.id, ["hung before"], "It failed once.")

    async def sync_with_others_due(name):
        for owner in (user_id, other_user_id):
            _add_links(sync_service, engine, owner, [f"hung {name} {owner} {number}" for number in range(4)])
        await sync_service.sync_due(timedelta(minutes=30))

    await sync_with_others_due("first")
    assert len(hanging_fetches) == 4
    assert "hung before" not in hanging_fetches

    frozen_now.value += timedelta(minutes=30)  # Now 70 minutes since it was attempted.
    await sync_with_others_due("second")
    assert len(hanging_fetches) == 8
    assert "hung before" in hanging_fetches


async def test_a_link_that_becomes_due_does_not_wait_for_every_hanging_one(
    sync_service, engine, user_id, other_user_id, hanging_fetches, monkeypatch
):
    monkeypatch.setattr(sync_module, "BACKGROUND_CHECK_PERIOD", timedelta(seconds=0.2))
    monkeypatch.setattr(sync_module, "FETCH_TIMEOUT", timedelta(seconds=0.3))
    hung = [f"hung {number}" for number in range(12)]
    _add_links(sync_service, engine, user_id, hung)

    await sync_service.sync_due(timedelta(minutes=30))
    assert sorted(hanging_fetches) == sorted(hung[:3])  # The rest would each start after the period.

    _add_links(sync_service, engine, other_user_id, ["healthy"])
    await sync_service.sync_due(timedelta(minutes=30))
    assert "healthy" in hanging_fetches[3:]

    # Those left out get their turn, before the ones that already hung.
    for _ in range(2):
        await sync_service.sync_due(timedelta(minutes=30))
    assert set(hung) <= set(hanging_fetches)


async def test_deleting_a_link_deletes_its_data(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")

    with Session(engine) as session:
        session.delete(session.scalars(select(Link)).one())
        session.commit()

        for table in (Connection, Account, Transaction):
            assert session.scalar(select(func.count()).select_from(table)) == 0


async def test_storage_failure_is_recorded_and_keeps_cooldown_and_data(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")

    def fail(*args, **kwargs):
        raise RuntimeError("database detail")

    monkeypatch.setattr(sync_module, "store_result", fail)
    frozen_now.value = NOW + timedelta(hours=1)
    assert await sync_service.sync_link(_link(engine).id) is True

    link = _link(engine)
    assert link.last_sync_error == "An unexpected error occurred while syncing."
    assert link.last_sync_attempt_at == NOW + timedelta(hours=1)
    assert link.last_synced_at == NOW
    assert set(_transactions(engine)) == {"T1"}

    # The failed attempt still counts towards the cooldown, protecting provider rate limits.
    frozen_now.value = NOW + timedelta(hours=1, minutes=5)
    assert await sync_service.sync_user(user_id) is False
    assert len(fake_provider.fetch_starts) == 2


async def test_link_deleted_during_sync_is_not_an_error(
    sync_service, engine, user_id, fake_provider, monkeypatch, make_result, make_transaction
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    async def fetch_then_disconnect(self, start, end=None) -> FetchResult:
        with Session(engine) as session:
            session.delete(session.get_one(Link, link_id))
            session.commit()
        return make_result([make_transaction("T1", NOW)])

    monkeypatch.setattr(fake_provider, "fetch", fetch_then_disconnect)

    assert await sync_service.sync_link(link_id) is True
    with Session(engine) as session:
        for table in (Link, Connection, Account, Transaction):
            assert session.scalar(select(func.count()).select_from(table)) == 0


@pytest.mark.parametrize("attempted", [False, True], ids=["starting", "recording-a-failure"])
async def test_link_deleted_just_before_a_sync_writes_to_it_is_not_an_error(
    sync_service, engine, user_id, fake_provider, attempted
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id
    fetches = len(fake_provider.fetch_starts)
    fake_provider.result = ProviderUnavailableError("Down")
    writes = []

    def disconnect_first(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE links") and ("last_sync_error" in statement or not attempted) and not writes:
            writes.append(statement)
            with Session(engine) as other:
                other.execute(delete(Link).where(Link.id == link_id))
                other.commit()

    event.listen(engine, "before_cursor_execute", disconnect_first)

    assert await sync_service.sync_link(link_id) is attempted

    assert writes
    assert len(fake_provider.fetch_starts) == fetches + attempted
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Link)) == 0


async def test_link_deleted_right_after_connecting_is_not_an_error(sync_service, engine, user_id, fake_provider):
    inserted, deleted = [], []

    def disconnect(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO links"):
            inserted.append(statement)
        elif inserted and not deleted and statement.startswith("SELECT links"):
            deleted.append(statement)
            with Session(engine) as other:
                other.execute(delete(Link))
                other.commit()

    event.listen(engine, "before_cursor_execute", disconnect)

    await sync_service.connect(user_id, "fake", "token")

    assert deleted
    assert fake_provider.fetch_starts == []
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Link)) == 0


@pytest.mark.parametrize(
    "issue",
    [
        FetchIssue(code="con.auth", message="Reauthenticate", connection_id="CON-1"),
        FetchIssue(code="gen.", message="Something went wrong"),
    ],
    ids=["connection", "unscoped"],
)
async def test_keeps_pending_transactions_when_an_issue_may_cover_the_account(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction, issue
):
    fake_provider.result = make_result([make_transaction("PENDING", None)])
    await sync_service.connect(user_id, "fake", "token")

    fake_provider.result = make_result([], issues=[issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"PENDING"}


async def test_issue_for_another_connection_does_not_keep_vanished_pending(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("PENDING", None)])
    await sync_service.connect(user_id, "fake", "token")

    issue = FetchIssue(code="con.auth", message="Reauthenticate", connection_id="CON-2")
    fake_provider.result = make_result([], issues=[issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == set()


async def test_sync_due_respects_a_cooldown_longer_than_the_interval(sync_service, user_id, fake_provider, frozen_now):
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(minutes=10)
    await sync_service.sync_due(timedelta(minutes=5))
    assert len(fake_provider.fetch_starts) == 1

    frozen_now.value = NOW + timedelta(minutes=20)
    await sync_service.sync_due(timedelta(minutes=5))
    assert len(fake_provider.fetch_starts) == 2


async def test_duplicate_accounts_in_one_result_are_stored_once(
    sync_service, engine, user_id, fake_provider, make_result, make_transaction
):
    result = make_result([make_transaction("T1", NOW)])
    fake_provider.result = FetchResult(
        connections=result.connections,
        accounts=result.accounts * 2,
        transactions=result.transactions,
        issues=[],
    )

    await sync_service.connect(user_id, "fake", "token")

    assert _link(engine).last_sync_error is None
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Account)) == 1
    assert set(_transactions(engine)) == {"T1"}


async def test_resync_of_the_same_data_is_idempotent(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW), make_transaction("P1", None)])
    await sync_service.connect(user_id, "fake", "token")
    before = {key: (t.id, t.amount, t.pending, t.occurred_at) for key, t in _transactions(engine).items()}

    frozen_now.value = NOW + timedelta(hours=1)
    await sync_service.sync_link(_link(engine).id)

    after = {key: (t.id, t.amount, t.pending, t.occurred_at) for key, t in _transactions(engine).items()}
    assert after == before


async def test_link_locks_are_freed_once_no_sync_needs_them(sync_service, engine, user_id, fake_provider):
    await sync_service.connect(user_id, "fake", "token")
    await sync_service.sync_link(_link(engine).id)
    await sync_service.sync_link(12345)  # A link that doesn't exist.

    assert sync_service._locks == {}


async def test_concurrent_syncs_of_a_link_still_take_turns(sync_service, engine, user_id, fake_provider, monkeypatch):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id
    running = 0
    overlapped = False
    real_fetch = fake_provider.fetch

    async def slow_fetch(self, start, end=None):
        nonlocal running, overlapped
        running += 1
        overlapped |= running > 1
        await asyncio.sleep(0.01)
        running -= 1
        return await real_fetch(self, start, end)

    monkeypatch.setattr(fake_provider, "fetch", slow_fetch)
    await asyncio.gather(*(sync_service.sync_link(link_id) for _ in range(3)))

    assert not overlapped
    assert len(fake_provider.fetch_starts) == 4
    assert sync_service._locks == {}


def _two_account_result(make_transaction, issues=None):
    result = make_result_with_second_account(make_transaction)
    return FetchResult(result.connections, result.accounts, result.transactions, issues or [])


def make_result_with_second_account(make_transaction) -> FetchResult:
    from transactions_core import Account, Connection
    from transactions_core import Transaction as CoreTransaction

    connection = Connection(id="CON-1", name="Big Bank")
    accounts = [
        Account(
            id=account_id,
            connection_id="CON-1",
            name=account_id,
            currency="CAD",
            balance=Decimal("1"),
            balance_date=NOW,
        )
        for account_id in ("ACT-1", "ACT-2")
    ]
    transactions: list[CoreTransaction] = [
        make_transaction("T1", NOW),
        CoreTransaction(
            id="T2",
            connection_id="CON-1",
            account_id="ACT-2",
            amount=Decimal("-5"),
            description="Other account",
            posted_at=NOW,
        ),
    ]
    return FetchResult([connection], accounts, transactions, [])


async def test_one_failing_account_is_reported_while_the_others_are_stored(
    sync_service, engine, user_id, fake_provider, make_transaction
):
    fake_provider.result = _two_account_result(
        make_transaction, [FetchIssue("con.auth", "Reauthenticate ACT-2", "CON-1", "ACT-2")]
    )

    await sync_service.connect(user_id, "fake", "token")

    link = _link(engine)
    assert set(_transactions(engine)) == {"T1", "T2"}
    assert link.last_sync_error is None
    assert link.last_synced_at == NOW
    assert link.sync_issues == ["Reauthenticate ACT-2"]


async def test_a_failing_link_does_not_stop_the_others(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    await sync_service.connect(user_id, "fake", "good")
    await sync_service.connect(user_id, "fake", "failing")

    async def fetch(self, start, end=None):
        if self.credentials["token"] == "failing":
            raise ProviderUnavailableError("Could not reach the server.")
        return make_result([make_transaction("NEW", NOW)])

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    frozen_now.value = NOW + timedelta(hours=1)
    await sync_service.sync_due(timedelta(minutes=30))

    with Session(engine) as session:
        errors = sorted(link.last_sync_error or "" for link in session.scalars(select(Link)))
    assert errors == ["", "Could not reach the server."]
    assert "NEW" in _transactions(engine)


async def test_a_hung_provider_times_out_and_keeps_data(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW)])
    await sync_service.connect(user_id, "fake", "token")

    async def hang(self, start, end=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(fake_provider, "fetch", hang)
    monkeypatch.setattr(sync_module, "FETCH_TIMEOUT", timedelta(0))
    frozen_now.value = NOW + timedelta(hours=1)

    assert await sync_service.sync_link(_link(engine).id) is True

    link = _link(engine)
    assert link.last_sync_error == sync_module.TIMEOUT_ERROR
    assert link.last_sync_attempt_at == NOW + timedelta(hours=1)
    assert link.last_synced_at == NOW
    assert set(_transactions(engine)) == {"T1"}
    assert sync_service._locks == {}  # The link's lock was released.


async def test_provider_errors_and_issues_never_show_credentials(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    secret_url = "https://alice:hunter2pw@bridge.example/simplefin"

    await sync_service.connect(user_id, "fake", "tok-en-secret-value")

    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = ProviderUnavailableError(f"GET {secret_url} failed; token tok-en-secret-value rejected")
    await sync_service.sync_link(_link(engine).id)
    error = _link(engine).last_sync_error
    assert error is not None
    for leaked in ("hunter2pw", "alice", "tok-en-secret-value"):
        assert leaked not in error

    frozen_now.value = NOW + timedelta(hours=2)
    fake_provider.result = make_result(
        [], [FetchIssue("gen.", f"Bank said: {secret_url} tok-en-secret-value " + "x" * 1000)]
    )
    await sync_service.sync_link(_link(engine).id)
    (issue,) = _link(engine).sync_issues
    assert "hunter2pw" not in issue and "alice" not in issue and "tok-en-secret-value" not in issue
    assert len(issue) <= sync_module.MAX_ISSUE_LENGTH


def test_redact_masks_stored_secrets_and_url_user_info():
    secrets = sync_module._secrets({"access_url": "https://u:p4ss@host.example/x", "n": 1})
    text = "bad https://u:p4ss@host.example/x and other https://someone:else@elsewhere.example"
    redacted = sync_module.redact(text, secrets)
    assert "p4ss" not in redacted and "someone" not in redacted
    assert "elsewhere.example" in redacted


async def test_failure_midway_through_storing_rolls_everything_back(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("T1", NOW, amount="-1.00")])
    await sync_service.connect(user_id, "fake", "token")
    before = _snapshot(engine)

    real = sync_module._upsert_transactions

    def write_then_fail(session, accounts, fetched):
        real(session, accounts, fetched)  # Accounts, connections and transactions are all written...
        session.flush()
        raise RuntimeError("disk full")  # ...and then the write dies.

    monkeypatch.setattr(sync_module, "_upsert_transactions", write_then_fail)
    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = _two_account_result(make_transaction)
    fake_provider.result.transactions[0] = make_transaction("T1", NOW, amount="-99.00")

    await sync_service.sync_link(_link(engine).id)

    assert _snapshot(engine) == before
    link = _link(engine)
    assert link.last_sync_error == sync_module.UNEXPECTED_ERROR
    assert link.last_synced_at == NOW


async def test_failure_while_deleting_vanished_pending_keeps_the_upserts_out(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    fake_provider.result = make_result([make_transaction("P1", None), make_transaction("T1", NOW, amount="-1.00")])
    await sync_service.connect(user_id, "fake", "token")
    before = _snapshot(engine)

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(sync_module, "_delete_vanished_pending", fail)
    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = make_result([make_transaction("T1", NOW, amount="-50.00")])

    await sync_service.sync_link(_link(engine).id)

    assert _snapshot(engine) == before


async def test_an_interrupted_sync_leaves_previous_data_intact(
    sync_service, engine, user_id, fake_provider, frozen_now, monkeypatch, make_result, make_transaction
):
    """Even a BaseException (e.g. shutdown) mid-write must not commit half a sync."""
    fake_provider.result = make_result([make_transaction("T1", NOW, amount="-1.00")])
    await sync_service.connect(user_id, "fake", "token")
    before = _snapshot(engine)

    class Interrupted(BaseException):
        pass

    real = sync_module._upsert_transactions

    def write_then_interrupt(session, accounts, fetched):
        real(session, accounts, fetched)
        session.flush()
        raise Interrupted

    monkeypatch.setattr(sync_module, "_upsert_transactions", write_then_interrupt)
    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = make_result([make_transaction("T1", NOW, amount="-50.00"), make_transaction("T2", NOW)])

    with pytest.raises(Interrupted):
        await sync_service.sync_link(_link(engine).id)

    assert _snapshot(engine) == before
    assert sync_service._locks == {}


def _snapshot(engine):
    with Session(engine) as session:
        return (
            [(c.external_id, c.name) for c in session.scalars(select(Connection).order_by(Connection.id))],
            [(a.external_id, a.name, a.balance) for a in session.scalars(select(Account).order_by(Account.id))],
            [
                (t.external_id, t.amount, t.pending, t.description)
                for t in session.scalars(select(Transaction).order_by(Transaction.id))
            ],
        )


def _with_second_account(result: FetchResult) -> FetchResult:
    """``result`` plus a bank added on the provider's side after the link was connected."""
    return replace(
        result,
        connections=[*result.connections, replace(result.connections[0], id="CON-2", name="New Bank")],
        accounts=[*result.accounts, replace(result.accounts[0], id="ACT-2", connection_id="CON-2", name="Savings")],
    )


def _serve(monkeypatch, fake_provider, result: FetchResult, long_fetch_error: Exception | None = None) -> None:
    """Serve only transactions dated inside the requested window, as real providers do."""

    async def fetch(self, start: datetime, end: datetime):
        fake_provider.fetch_starts.append(start)
        if long_fetch_error is not None and end - start >= INITIAL_HISTORY:
            raise long_fetch_error
        inside = [t for t in result.transactions if t.occurred_at and start <= t.occurred_at < end]
        return replace(result, transactions=inside)

    monkeypatch.setattr(fake_provider, "fetch", fetch)


async def test_an_account_added_later_gets_its_full_initial_history(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    frozen_now.value = now = NOW + timedelta(days=30)
    old = replace(make_transaction("OLD", now - timedelta(days=60)), connection_id="CON-2", account_id="ACT-2")
    _serve(monkeypatch, fake_provider, _with_second_account(make_result([old])))
    # Synced recently, so the usual window is two weeks.
    with Session(engine) as session:
        session.get_one(Link, link_id).last_synced_at = now - timedelta(hours=6)
        session.commit()
    fake_provider.fetch_starts.clear()
    await sync_service.sync_link(link_id)

    assert fake_provider.fetch_starts == [now - timedelta(hours=6) - OVERLAP, now - INITIAL_HISTORY]
    assert set(_transactions(engine)) == {"OLD"}

    # Known now, so it costs no further requests.
    frozen_now.value = now + timedelta(hours=6)
    fake_provider.fetch_starts.clear()
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts == [now - OVERLAP]


@pytest.mark.parametrize("error", [ProviderUnavailableError("busy"), TimeoutError(), KeyError("bug")])
async def test_a_new_account_waits_for_the_next_sync_if_its_history_cannot_be_fetched(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch, error
):
    fake_provider.result = make_result([make_transaction("VANISHED", None)])
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    frozen_now.value = now = NOW + timedelta(hours=6)
    known = make_transaction("KNOWN", now - timedelta(days=1))
    old = replace(make_transaction("OLD", now - timedelta(days=60)), connection_id="CON-2", account_id="ACT-2")
    result = _with_second_account(make_result([known, old]))
    _serve(monkeypatch, fake_provider, result, long_fetch_error=error)
    await sync_service.sync_link(link_id)

    # The accounts already known are still updated and pruned, and the delay is reported.
    assert set(_transactions(engine)) == {"KNOWN"}
    link = _link(engine)
    assert link.last_synced_at == now
    assert link.last_sync_error is None
    assert len(link.sync_issues) == 1 and "New accounts" in link.sync_issues[0]
    with Session(engine) as session:
        assert session.scalars(select(Account.external_id)).all() == ["ACT-1"]

    frozen_now.value = now + timedelta(hours=6)
    _serve(monkeypatch, fake_provider, result)
    await sync_service.sync_link(link_id)
    assert set(_transactions(engine)) == {"KNOWN", "OLD"}
    assert _link(engine).sync_issues == []


async def test_a_new_account_waits_if_its_history_comes_back_incomplete(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    await sync_service.connect(user_id, "fake", "token")
    frozen_now.value = NOW + timedelta(hours=6)
    gap = FetchIssue(PARTIAL_FETCH_CODE, "Older transactions were not fetched")
    fake_provider.result = replace(_with_second_account(make_result([])), issues=[gap])

    await sync_service.sync_link(_link(engine).id)

    with Session(engine) as session:
        assert session.scalars(select(Account.external_id)).all() == ["ACT-1"]


async def test_nothing_is_stored_if_looking_up_new_accounts_fails(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, monkeypatch
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id
    frozen_now.value = NOW + timedelta(hours=6)
    fake_provider.result = _with_second_account(make_result([]))

    def locked(link_id, result):
        raise RuntimeError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(sync_service, "_new_accounts", locked)
        await sync_service.sync_link(link_id)
    link = _link(engine)
    assert (link.last_synced_at, link.last_sync_error) == (NOW, sync_module.UNEXPECTED_ERROR)
    with Session(engine) as session:
        assert session.scalars(select(Account.external_id)).all() == ["ACT-1"]

    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == frozen_now.value - INITIAL_HISTORY


async def test_partial_history_does_not_advance_last_synced_at(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    gap = FetchIssue(PARTIAL_FETCH_CODE, "Older transactions were not fetched: boom")
    fake_provider.result = make_result([make_transaction("T1", NOW - timedelta(days=1))], [gap])

    await sync_service.connect(user_id, "fake", "token")

    link = _link(engine)
    assert link.last_synced_at is None  # Retried in full next time.
    assert link.sync_issues == [gap.message]
    assert set(_transactions(engine)) == {"T1"}

    later = NOW + timedelta(hours=1)
    frozen_now.value = later
    fake_provider.result = make_result([make_transaction("T1", NOW - timedelta(days=1))])
    await sync_service.sync_link(link.id)

    assert fake_provider.fetch_starts[-1] == later - INITIAL_HISTORY
    link = _link(engine)
    assert link.last_synced_at == later
    assert link.sync_issues == []


async def test_partial_history_keeps_existing_watermark(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id
    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = make_result([], [FetchIssue(PARTIAL_FETCH_CODE, "gap")])
    await sync_service.sync_link(link_id)
    assert _link(engine).last_synced_at == NOW

    frozen_now.value = NOW + timedelta(hours=2)
    fake_provider.result = make_result([])
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == NOW - OVERLAP
    assert _link(engine).last_synced_at == NOW + timedelta(hours=2)


async def test_long_provider_error_is_capped(sync_service, engine, user_id, fake_provider, frozen_now):
    await sync_service.connect(user_id, "fake", "token")
    frozen_now.value = NOW + timedelta(hours=1)
    fake_provider.result = ProviderUnavailableError("down " + "x" * 5000)

    await sync_service.sync_link(_link(engine).id)

    error = _link(engine).last_sync_error
    assert error is not None and error.startswith("down ")
    assert len(error) == sync_module.MAX_ERROR_LENGTH


async def test_catch_up_after_repeated_partial_fetches_is_bounded(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id
    fake_provider.result = make_result([], [FetchIssue(PARTIAL_FETCH_CODE, "gap")])

    frozen_now.value = NOW + timedelta(hours=1)
    await sync_service.sync_link(link_id)
    assert _link(engine).last_synced_at == NOW

    # The old window keeps failing; once the start is clamped the watermark advances instead of freezing.
    frozen_now.value = NOW + timedelta(days=400)
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == frozen_now.value - sync_module.MAX_CATCH_UP
    assert _link(engine).last_synced_at == frozen_now.value

    later = frozen_now.value + timedelta(hours=1)
    frozen_now.value = later
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == later - timedelta(hours=1) - OVERLAP
    assert _link(engine).last_synced_at == later - timedelta(hours=1)


def _two_connection_result(transactions, issues) -> FetchResult:
    """One link with CON-1/ACT-1 and CON-2/ACT-2; CON-2 is left undescribed, as when its record was malformed."""
    from transactions_core import Account, Connection

    accounts = [
        Account(
            id=account_id,
            connection_id=connection_id,
            name=account_id,
            currency="CAD",
            balance=Decimal("1"),
            balance_date=NOW,
        )
        for connection_id, account_id in (("CON-1", "ACT-1"), ("CON-2", "ACT-2"))
    ]
    return FetchResult([Connection(id="CON-1", name="Big Bank")], accounts, transactions, issues)


def _pending(external_id: str, connection_id: str, account_id: str):
    from transactions_core import Transaction as CoreTransaction

    return CoreTransaction(
        id=external_id,
        connection_id=connection_id,
        account_id=account_id,
        amount=Decimal("-5"),
        description=f"Pending {external_id}",
        posted_at=None,
        pending=True,
    )


async def test_malformed_connection_issue_keeps_pending_only_for_that_connections_accounts(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _two_connection_result(
        [_pending("P1", "CON-1", "ACT-1"), _pending("P2", "CON-2", "ACT-2")], []
    )
    await sync_service.connect(user_id, "fake", "token")
    assert set(_transactions(engine)) == {"P1", "P2"}

    issue = FetchIssue("client.invalid_data", "Skipped a connection", connection_id="CON-2")
    fake_provider.result = _two_connection_result([], [issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"P2"}
    with Session(engine) as session:
        assert set(session.scalars(select(Connection.external_id))) == {"CON-1", "CON-2"}
        assert set(session.scalars(select(Account.external_id))) == {"ACT-1", "ACT-2"}


async def test_unscoped_issue_keeps_pending_for_every_connection_of_the_link(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _two_connection_result(
        [_pending("P1", "CON-1", "ACT-1"), _pending("P2", "CON-2", "ACT-2")], []
    )
    await sync_service.connect(user_id, "fake", "token")

    issue = FetchIssue("client.invalid_data", "Skipped a connection")
    fake_provider.result = _two_connection_result([], [issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"P1", "P2"}


async def test_connection_scoped_issue_still_prunes_when_its_connection_has_nothing_pending(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _two_connection_result([_pending("P1", "CON-1", "ACT-1")], [])
    await sync_service.connect(user_id, "fake", "token")

    issue = FetchIssue("client.invalid_data", "Skipped a connection", connection_id="CON-2")
    fake_provider.result = _two_connection_result([], [issue])
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == set()


async def test_recovers_history_missed_while_a_bank_reported_a_problem(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction
):
    """Syncs succeed while one bank needs attention, but what it posts meanwhile only arrives once it is fixed."""
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    broken = FetchIssue("con.auth", "Sign in to Big Bank again", connection_id="CON-1")
    fake_provider.result = make_result([], [broken])
    for day in range(1, 31):
        frozen_now.value = NOW + timedelta(days=day)
        await sync_service.sync_link(link_id)
    assert _link(engine).last_synced_at == frozen_now.value

    # An attempt that fails outright in between must not lose track of the problem.
    frozen_now.value += timedelta(hours=1)
    fake_provider.result = ProviderUnavailableError("down")
    await sync_service.sync_link(link_id)

    frozen_now.value += timedelta(days=1)
    fake_provider.result = make_result([make_transaction("MISSED", NOW + timedelta(days=5))])
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == frozen_now.value - INITIAL_HISTORY
    assert set(_transactions(engine)) == {"MISSED"}

    # Caught up, so the next sync is back to the usual window.
    recovered = frozen_now.value
    frozen_now.value += timedelta(hours=1)
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts[-1] == recovered - OVERLAP


async def test_a_reported_problem_never_shortens_a_longer_catch_up(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    fake_provider.result = make_result([], [FetchIssue("con.auth", "Sign in again", connection_id="CON-1")])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(days=100)
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == NOW - OVERLAP


@pytest.mark.parametrize(
    "issue",
    [
        FetchIssue("gen.", "Requested date range is too long"),
        FetchIssue(INVALID_DATA_CODE, "Skipped a transaction", connection_id="CON-1", account_id="ACT-1"),
    ],
    ids=["general notice", "malformed record"],
)
async def test_issues_a_wider_window_could_bring_back_do_not_widen_it(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, issue
):
    fake_provider.result = make_result([], [issue])
    await sync_service.connect(user_id, "fake", "token")

    frozen_now.value = NOW + timedelta(hours=1)
    await sync_service.sync_link(_link(engine).id)

    assert fake_provider.fetch_starts[-1] == NOW - OVERLAP


def _broken_second_bank(result: FetchResult) -> FetchResult:
    issue = FetchIssue("con.auth", "Sign in to New Bank again", connection_id="CON-2")
    return replace(_with_second_account(result), issues=[issue])


@pytest.mark.parametrize("error", [ProviderUnavailableError("too much"), TimeoutError(), KeyError("bug")])
async def test_a_failing_longer_fetch_does_not_hold_back_new_transactions(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch, error
):
    fake_provider.result = _broken_second_bank(make_result([]))
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    # Bank 2 is fixed, but the provider can't serve 90 days, however often it is asked.
    missed = replace(make_transaction("MISSED", NOW - timedelta(days=30)), connection_id="CON-2", account_id="ACT-2")
    for day in (1, 2):
        frozen_now.value = now = NOW + timedelta(days=day)
        result = _with_second_account(make_result([make_transaction(f"NEW-{day}", now - timedelta(hours=1)), missed]))
        _serve(monkeypatch, fake_provider, result, long_fetch_error=error)
        await sync_service.sync_link(link_id)

        link = _link(engine)
        assert f"NEW-{day}" in _transactions(engine)
        assert (link.last_synced_at, link.last_sync_error) == (now, None)
        assert len(link.sync_issues) == 1 and "missed earlier" in link.sync_issues[0]
    assert "MISSED" not in _transactions(engine)

    # The missed history is still fetched at the next daily try once the provider can serve it.
    frozen_now.value += timedelta(days=1)
    _serve(monkeypatch, fake_provider, result)
    await sync_service.sync_link(link_id)
    assert set(_transactions(engine)) == {"NEW-1", "NEW-2", "MISSED"}
    assert _link(engine).sync_issues == []


async def test_a_notice_about_the_longer_fetch_does_not_keep_vanished_pending(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch
):
    """Bank 1 is healthy; bank 2 stays broken, so this sync also makes the longer request."""
    pending = make_transaction("PENDING", None, transacted_at=NOW - timedelta(days=1))
    fake_provider.result = _broken_second_bank(make_result([pending]))
    await sync_service.connect(user_id, "fake", "token")
    assert set(_transactions(engine)) == {"PENDING"}

    # An older pending transaction, which only the longer request returns, is stored rather than seen as vanished.
    older = make_transaction("OLDER-PENDING", None, transacted_at=NOW - timedelta(days=40))
    result = _broken_second_bank(make_result([make_transaction("POSTED", NOW), older]))
    notice = FetchIssue("gen.", "Requested date range exceeds 45 days")

    async def fetch(self, start: datetime, end: datetime):
        inside = [t for t in result.transactions if t.occurred_at and start <= t.occurred_at < end]
        issues = [*result.issues, notice] if end - start > timedelta(days=45) else result.issues
        return replace(result, transactions=inside, issues=issues)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    frozen_now.value = NOW + timedelta(days=1)
    await sync_service.sync_link(_link(engine).id)

    assert set(_transactions(engine)) == {"POSTED", "OLDER-PENDING"}
    assert _link(engine).sync_issues == ["Sign in to New Bank again", notice.message]


@pytest.mark.parametrize(
    ("longer_issue", "expected"),
    [
        (None, {"POSTED"}),
        (FetchIssue("con.auth", "Sign in again", connection_id="CON-1"), {"PENDING", "POSTED"}),
        (FetchIssue("act.", "Incomplete", connection_id="CON-1", account_id="ACT-1"), {"PENDING", "POSTED"}),
        (FetchIssue("act.", "Incomplete", connection_id="CON-9", account_id="ACT-1"), {"PENDING", "POSTED"}),
        (FetchIssue("gen.", "Something is incomplete"), {"PENDING", "POSTED"}),
    ],
    ids=["no problem", "its bank", "its account", "its account id under an unknown bank", "general notice"],
)
async def test_a_pending_transaction_that_posts_between_the_two_requests_is_stored_once(
    sync_service,
    engine,
    user_id,
    fake_provider,
    frozen_now,
    make_result,
    make_transaction,
    monkeypatch,
    longer_issue,
    expected,
):
    """Bank 2 stays broken, so the sync makes the longer request too. A problem there may be why it is missing."""
    pending = make_transaction("PENDING", None, transacted_at=NOW - timedelta(days=1))
    before = _broken_second_bank(make_result([pending]))
    after = _broken_second_bank(make_result([make_transaction("POSTED", NOW, transacted_at=pending.transacted_at)]))
    if longer_issue:
        after = replace(after, issues=[*after.issues, longer_issue])
    fake_provider.result = before
    await sync_service.connect(user_id, "fake", "token")
    answers = [before, after]

    async def fetch(self, start, end=None):
        return answers.pop(0)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    frozen_now.value = NOW + timedelta(days=1)
    await sync_service.sync_link(_link(engine).id)

    assert not answers
    assert set(_transactions(engine)) == expected


async def test_missed_history_is_still_owed_after_a_new_account_was_delayed(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch
):
    fake_provider.result = make_result([], [FetchIssue("con.auth", "Sign in again", connection_id="CON-1")])
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    # Bank 1 is fixed just as a new bank appears, whose history can't be fetched. Then the new bank is gone again.
    frozen_now.value = NOW + timedelta(days=1)
    missed = make_transaction("MISSED", NOW - timedelta(days=30))
    error = ProviderUnavailableError("busy")
    _serve(monkeypatch, fake_provider, _with_second_account(make_result([missed])), long_fetch_error=error)
    await sync_service.sync_link(link_id)
    assert set(_transactions(engine)) == set()

    _serve(monkeypatch, fake_provider, make_result([missed]))
    await sync_service.sync_link(link_id)
    assert set(_transactions(engine)) == {"MISSED"}


async def test_a_bank_that_stays_broken_costs_one_extra_request_a_day(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, make_transaction, monkeypatch
):
    """Providers limit requests per day. The other bank's missed history must not wait for the broken one."""
    both_broken = [FetchIssue("con.auth", "Sign in again", connection_id=id) for id in ("CON-1", "CON-2")]
    fake_provider.result = replace(_with_second_account(make_result([])), issues=both_broken)
    await sync_service.connect(user_id, "fake", "token")
    link_id = _link(engine).id

    async def sync_hourly(result: FetchResult, hours: int) -> list[datetime]:
        """The starts of the longer requests made."""
        _serve(monkeypatch, fake_provider, result)
        fake_provider.fetch_starts.clear()
        longer: list[datetime] = []
        for _ in range(hours):
            frozen_now.value += timedelta(hours=1)
            await sync_service.sync_link(link_id)
            longer += [
                start for start in fake_provider.fetch_starts[-1:] if start == frozen_now.value - INITIAL_HISTORY
            ]
        assert len(fake_provider.fetch_starts) == hours + len(longer)
        return longer

    # The first sync after the problem looks back at once, the rest of the day only uses the usual window.
    assert len(await sync_hourly(fake_provider.result, 1)) == 1
    missed = make_transaction("MISSED", NOW - timedelta(days=30))
    bank_1_fixed = _broken_second_bank(make_result([missed]))
    assert await sync_hourly(bank_1_fixed, 23) == []
    assert _transactions(engine) == {}

    assert len(await sync_hourly(bank_1_fixed, 23)) == 1
    assert set(_transactions(engine)) == {"MISSED"}

    # Bank 2 is fixed between two tries: its history is still owed, and Settings says so.
    missed_2 = replace(
        make_transaction("MISSED-2", NOW - timedelta(days=20)), connection_id="CON-2", account_id="ACT-2"
    )
    all_fixed = _with_second_account(make_result([missed, missed_2]))
    assert await sync_hourly(all_fixed, 1) == []
    assert _link(engine).sync_issues == [sync_module.MISSED_HISTORY_WAITING]
    assert len(await sync_hourly(all_fixed, 48)) == 1
    assert set(_transactions(engine)) == {"MISSED", "MISSED-2"}
    assert _link(engine).sync_issues == []


async def test_a_look_back_that_could_not_be_stored_counts_towards_the_daily_limit(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, monkeypatch
):
    fake_provider.result = make_result([], [FetchIssue("con.auth", "Sign in again", connection_id="CON-1")])
    await sync_service.connect(user_id, "fake", "token")
    fake_provider.fetch_starts.clear()

    def fail(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(sync_module, "store_result", fail)
    for _ in range(3):
        frozen_now.value += timedelta(hours=1)
        await sync_service.sync_link(_link(engine).id)

    assert len(fake_provider.fetch_starts) == 4


def _fail_longer_fetches(monkeypatch, fake_provider, short: FetchResult, message: str, *, raises: bool) -> None:
    """Answers the usual window with ``short``, and a fetch of the initial history with ``message`` as its failure."""

    async def fetch(self, start, end=None) -> FetchResult:
        if start > sync_module.utcnow() - INITIAL_HISTORY:
            return short
        if raises:
            raise ProviderUnavailableError(message)
        return replace(short, issues=[FetchIssue(PARTIAL_FETCH_CODE, message)])

    monkeypatch.setattr(fake_provider, "fetch", fetch)


@pytest.mark.parametrize("raises", [False, True])
async def test_a_huge_history_error_is_not_copied_whole_for_each_new_account(
    sync_service, engine, user_id, fake_provider, make_result, monkeypatch, raises
):
    await sync_service.connect(user_id, "fake", "token")
    short = make_result([])
    new = [replace(short.accounts[0], id=f"NEW-{i}", name=f"New {i}") for i in range(200)]
    short = replace(short, accounts=[*short.accounts, *new])
    _fail_longer_fetches(monkeypatch, fake_provider, short, "x" * 1_000_000, raises=raises)

    tracemalloc.start()
    try:
        await sync_service.sync_link(_link(engine).id)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 20_000_000
    issues = _link(engine).sync_issues
    assert len(issues) == 200
    assert issues[0].startswith("New accounts are added once their history can be fetched: New 0. x")


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("new_account", [True, False])
@pytest.mark.parametrize(
    ("password_length", "repeats"),
    [
        pytest.param(64, 60, id="repeated"),  # Masking shrinks 10,000 characters to a few hundred.
        pytest.param(12_000, 1, id="long"),
    ],
)
async def test_a_long_history_error_never_shows_part_of_a_credential(
    sync_service,
    engine,
    user_id,
    fake_provider,
    frozen_now,
    make_result,
    monkeypatch,
    password_length,
    repeats,
    new_account,
    raises,
):
    user, password = "ab" * 32, "cd" * (password_length // 2)
    url = f"https://{user}:{password}@bridge.example/simplefin/accounts"
    if not new_account:
        # A bank with a problem makes a later sync fetch what was missed.
        fake_provider.result = make_result([], [FetchIssue("con.auth", "Log in again", connection_id="CON-1")])
    await sync_service.connect(user_id, "fake", url)
    frozen_now.value = NOW + timedelta(days=2)
    short = _with_second_account(make_result([])) if new_account else make_result([])
    _fail_longer_fetches(monkeypatch, fake_provider, short, url * repeats, raises=raises)

    await sync_service.sync_link(_link(engine).id)

    (issue,) = _link(engine).sync_issues
    prefix = "New accounts are added once" if new_account else "Transactions missed earlier were not fetched: "
    assert issue.startswith(prefix)
    assert "***" in issue
    assert "abab" not in issue and "cdcd" not in issue
    assert len(issue) <= sync_module.MAX_ISSUE_LENGTH
