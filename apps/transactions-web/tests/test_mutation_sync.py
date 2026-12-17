"""Pins sync behaviour that mutation testing showed was untested.

Covers per-user scoping of ``sync_user``, the catch-up limit and its clamping, which issue
codes hold back the watermark, and that pruning vanished pending transactions stays inside
the account being pruned, redaction of every stored secret, and the stored length caps.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import (
    PARTIAL_FETCH_CODE,
    Account,
    Connection,
    FetchIssue,
    FetchResult,
    ProviderError,
    Transaction,
)
from transactions_core.security import Encryptor
from transactions_web import sync as sync_module
from transactions_web.models import Account as AccountRow
from transactions_web.models import Link, User
from transactions_web.models import Transaction as TransactionRow

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
SECRET_KEY = "test-secret-key-that-is-long-enough"
"""The ``sync_service`` fixture's key, from conftest."""


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


def _link(engine, link_id: int) -> Link:
    with Session(engine) as session:
        link = session.get(Link, link_id)
        assert link is not None
        return link


def _set_last_synced(engine, link_id: int, when: datetime) -> None:
    with Session(engine) as session:
        link = session.get(Link, link_id)
        assert link is not None
        link.last_synced_at = when
        link.last_sync_attempt_at = when
        session.commit()


async def _connect(sync_service, engine, user_id: int) -> int:
    await sync_service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        return session.scalars(select(Link.id).where(Link.user_id == user_id)).one()


async def test_sync_user_syncs_only_that_users_links(sync_service, engine, fake_provider, frozen_now):
    user_ids = []
    with Session(engine) as session:
        for name in ("first", "middle", "last"):
            user = User(username=name, password_hash="unused")
            session.add(user)
            session.flush()
            user_ids.append(user.id)
        session.commit()
    link_ids = [await _connect(sync_service, engine, user_id) for user_id in user_ids]

    later = NOW + timedelta(days=1)
    frozen_now.value = later
    assert await sync_service.sync_user(user_ids[1]) is True

    attempts = [_link(engine, link_id).last_sync_attempt_at for link_id in link_ids]
    assert attempts == [NOW, later, NOW]


async def test_catch_up_reaches_back_at_most_270_days(sync_service, engine, user_id, fake_provider):
    link_id = await _connect(sync_service, engine, user_id)
    _set_last_synced(engine, link_id, NOW - timedelta(days=400))

    await sync_service.sync_link(link_id)

    assert fake_provider.fetch_starts[-1] == NOW - timedelta(days=270)


async def test_a_clamped_start_advances_the_watermark_despite_a_gap(
    sync_service, engine, user_id, fake_provider, make_result
):
    """260 days ago minus the 14-day overlap is past the 270-day limit, so the start is clamped."""
    link_id = await _connect(sync_service, engine, user_id)
    _set_last_synced(engine, link_id, NOW - timedelta(days=260))
    fake_provider.result = make_result([], [FetchIssue(PARTIAL_FETCH_CODE, "gap")])

    await sync_service.sync_link(link_id)

    assert fake_provider.fetch_starts[-1] == NOW - timedelta(days=270)
    assert _link(engine, link_id).last_synced_at == NOW


async def test_an_unclamped_start_keeps_the_watermark_on_a_gap(
    sync_service, engine, user_id, fake_provider, make_result
):
    link_id = await _connect(sync_service, engine, user_id)
    previous = NOW - timedelta(days=250)
    _set_last_synced(engine, link_id, previous)
    fake_provider.result = make_result([], [FetchIssue(PARTIAL_FETCH_CODE, "gap")])

    await sync_service.sync_link(link_id)

    assert fake_provider.fetch_starts[-1] == previous - timedelta(days=14)
    assert _link(engine, link_id).last_synced_at == previous


@pytest.mark.parametrize("code", ["auth", "a.closed", "client.incomplete"])
async def test_other_issue_codes_still_advance_the_watermark(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result, code
):
    """Only the partial-fetch code holds the watermark back, including codes sorting before it."""
    link_id = await _connect(sync_service, engine, user_id)
    later = NOW + timedelta(days=1)
    frozen_now.value = later
    fake_provider.result = make_result([], [FetchIssue(code, "problem", account_id="ACT-1")])

    await sync_service.sync_link(link_id)

    assert _link(engine, link_id).last_synced_at == later


def _transaction(external_id: str, account_id: str, pending: bool) -> Transaction:
    return Transaction(
        id=external_id,
        connection_id="CON-1",
        account_id=account_id,
        amount=Decimal("-1.00"),
        description=external_id,
        posted_at=None if pending else NOW - timedelta(days=30),
        pending=pending,
    )


def _two_accounts(transactions: list[Transaction]) -> FetchResult:
    return FetchResult(
        connections=[Connection(id="CON-1", name="Bank")],
        accounts=[
            Account(
                id=account_id,
                connection_id="CON-1",
                name=account_id,
                currency="CAD",
                balance=Decimal(0),
                balance_date=NOW,
            )
            for account_id in ("ACT-1", "ACT-2")
        ],
        transactions=transactions,
        issues=[],
    )


async def test_pruning_vanished_pending_stays_within_each_account(
    sync_service, engine, user_id, fake_provider, frozen_now
):
    """Accounts can reuse each other's transaction ids; pruning one account must not touch the other's rows."""
    fake_provider.result = _two_accounts(
        [
            _transaction("X", "ACT-1", pending=False),
            _transaction("Y", "ACT-1", pending=True),
            _transaction("Z", "ACT-1", pending=True),
            _transaction("X", "ACT-2", pending=True),
            _transaction("Y", "ACT-2", pending=False),
            _transaction("Z", "ACT-2", pending=False),
        ]
    )
    link_id = await _connect(sync_service, engine, user_id)

    frozen_now.value = NOW + timedelta(days=1)
    # Y is still pending in ACT-1; Z vanished from ACT-1 and X from ACT-2; the posted rows are older history.
    fake_provider.result = _two_accounts([_transaction("Y", "ACT-1", pending=True)])
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        rows = session.execute(
            select(AccountRow.external_id, TransactionRow.external_id, TransactionRow.pending).join(AccountRow)
        ).all()
    assert sorted(rows) == [
        ("ACT-1", "X", False),
        ("ACT-1", "Y", True),
        ("ACT-2", "Y", False),
        ("ACT-2", "Z", False),
    ]
    assert _link(engine, link_id).last_sync_error is None


def _rows(engine) -> list[tuple[str, str, bool]]:
    with Session(engine) as session:
        return sorted(
            session.execute(
                select(AccountRow.external_id, TransactionRow.external_id, TransactionRow.pending).join(AccountRow)
            ).all()
        )


async def test_an_issue_naming_an_account_keeps_only_that_accounts_pending(
    sync_service, engine, user_id, fake_provider, frozen_now
):
    """An issue naming both an account and its connection limits the doubt to the account."""
    fake_provider.result = _two_accounts(
        [_transaction("P1", "ACT-1", pending=True), _transaction("P2", "ACT-2", pending=True)]
    )
    link_id = await _connect(sync_service, engine, user_id)

    frozen_now.value = NOW + timedelta(days=1)
    result = _two_accounts([])
    result.issues.append(FetchIssue("con.auth", "check ACT-1", connection_id="CON-1", account_id="ACT-1"))
    fake_provider.result = result
    await sync_service.sync_link(link_id)

    assert _rows(engine) == [("ACT-1", "P1", True)]


async def test_transactions_after_one_for_an_unknown_account_are_still_stored(
    sync_service, engine, user_id, fake_provider
):
    fake_provider.result = _two_accounts(
        [_transaction("LOST", "ACT-9", pending=False), _transaction("KEPT", "ACT-2", pending=False)]
    )

    await _connect(sync_service, engine, user_id)

    assert _rows(engine) == [("ACT-2", "KEPT", False)]


async def test_every_stored_secret_is_redacted_from_errors(sync_service, engine, user_id, fake_provider):
    """Values that are not strings or not URLs come first, so a loop that stops at them would leak the rest."""
    credentials = {"retries": 3, "endpoint": "http://[::1", "token": "hunter2-secret"}
    with Session(engine) as session:
        link = Link(
            user_id=user_id,
            provider="fake",
            encrypted_credentials=Encryptor.from_secret(SECRET_KEY).encrypt(json.dumps(credentials)),
        )
        session.add(link)
        session.commit()
        link_id = link.id
    fake_provider.result = ProviderError("Server said: bad token hunter2-secret")

    await sync_service.sync_link(link_id)

    error = _link(engine, link_id).last_sync_error
    assert error == "Server said: bad token ***"


async def test_stored_errors_and_issues_are_capped_at_500_and_300_characters(
    sync_service, engine, user_id, fake_provider, frozen_now, make_result
):
    link_id = await _connect(sync_service, engine, user_id)

    fake_provider.result = make_result([], [FetchIssue("gen.", "i" * 1000, account_id="ACT-1")])
    frozen_now.value = NOW + timedelta(days=1)
    await sync_service.sync_link(link_id)
    assert _link(engine, link_id).sync_issues == ["i" * 300]

    fake_provider.result = ProviderError("e" * 1000)
    frozen_now.value = NOW + timedelta(days=2)
    await sync_service.sync_link(link_id)
    assert _link(engine, link_id).last_sync_error == "e" * 500
