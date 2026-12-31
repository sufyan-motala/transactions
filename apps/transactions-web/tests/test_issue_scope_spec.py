"""Which accounts a reported issue protects from the removal of vanished pending transactions.

One link has two connections that both use the account id ``ACT-1``. Transactions are named after their account.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import Account, Connection, FetchIssue, FetchResult, ProviderUnavailableError, Transaction
from transactions_web import models
from transactions_web import sync as sync_module
from transactions_web.sync import ACCOUNT_HELD_CODE

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
A1, A2, B1, B3 = ("CON-A", "ACT-1"), ("CON-A", "ACT-2"), ("CON-B", "ACT-1"), ("CON-B", "ACT-3")
ACCOUNTS = (A1, A2, B1, B3)
Key = tuple[str, str]


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


def _transaction(key: Key, *, pending: bool) -> Transaction:
    return Transaction(
        id=f"{'pending' if pending else 'posted'} {key}",
        connection_id=key[0],
        account_id=key[1],
        amount=Decimal("-5"),
        description="Purchase",
        posted_at=None if pending else NOW - timedelta(days=1),
        pending=pending,
    )


def _account(key: Key) -> Account:
    return Account(id=key[1], connection_id=key[0], name=f"{key}", currency="CAD", balance=Decimal(1), balance_date=NOW)


def _result(accounts=ACCOUNTS, transactions=(), issues=()) -> FetchResult:
    connections = [Connection(id=i, name=f"Bank {i}") for i in sorted({key[0] for key in accounts})]
    return FetchResult(connections, [_account(key) for key in accounts], list(transactions), list(issues))


def _issue(connection_id: str | None = None, account_id: str | None = None, code: str = "bank.error") -> FetchIssue:
    return FetchIssue(code, "Something went wrong", connection_id=connection_id, account_id=account_id)


def _held(connection_id: str | None, account_id: str) -> FetchIssue:
    return _issue(connection_id, account_id, ACCOUNT_HELD_CODE)


async def _connect(sync_service, engine, fake_provider, user_id: int, accounts=ACCOUNTS) -> int:
    """Stores a pending and a posted transaction for each account, and returns the link's id."""
    fake_provider.result = _result(accounts, [_transaction(key, pending=p) for key in accounts for p in (True, False)])
    await sync_service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        link_id = session.scalars(select(models.Link.id).where(models.Link.user_id == user_id)).one()
    assert _stored(engine, link_id) == _expected(accounts, accounts)
    return link_id


def _stored(engine, link_id: int) -> set[str]:
    query = (
        select(models.Transaction.external_id)
        .join(models.Account, models.Transaction.account_id == models.Account.id)
        .join(models.Connection, models.Account.connection_id == models.Connection.id)
        .where(models.Connection.link_id == link_id)
    )
    with Session(engine) as session:
        return set(session.scalars(query))


def _expected(pending, accounts=ACCOUNTS) -> set[str]:
    """The pending transactions of the given accounts, and every posted one, as those are never removed."""
    return {_transaction(k, pending=True).id for k in pending} | {_transaction(k, pending=False).id for k in accounts}


@pytest.mark.parametrize(
    ("issues", "kept"),
    [
        pytest.param([], [], id="no-issue"),
        pytest.param([_issue(*A1)], [A1], id="fetched-pair"),
        pytest.param([_issue(*B1)], [B1], id="fetched-pair-on-other-connection"),
        pytest.param([_issue(None, "ACT-1")], [A1, B1], id="account-only"),
        pytest.param([_issue("CON-X", "ACT-1")], [A1, B1], id="unknown-connection"),
        pytest.param([_issue("CON-B", "ACT-2")], [A2], id="known-connection-without-account"),
        pytest.param([_issue("CON-X", "ACT-X")], [], id="unknown-pair"),
        pytest.param([_issue("CON-A")], [A1, A2], id="connection-only"),
        pytest.param([_issue()], ACCOUNTS, id="unscoped"),
        pytest.param([_held(*A1)], [], id="held-pair"),
        pytest.param([_held(None, "ACT-1")], [], id="held-account-only"),
        pytest.param([_held("CON-X", "ACT-1")], [], id="held-unknown-connection"),
        pytest.param([_held(*A1), _issue(*A1)], [A1], id="held-and-fetched-pair"),
        pytest.param([_issue(*A1), _issue(*B1)], [A1, B1], id="two-pairs-with-same-account-id"),
        pytest.param([_issue(*A1), _issue("CON-X", "ACT-1")], [A1, B1], id="fetched-pair-and-fallback"),
        pytest.param([_issue(*A2), _issue("CON-B")], [A2, B1, B3], id="pair-and-connection"),
        pytest.param([_issue(*A1), _issue()], ACCOUNTS, id="pair-and-unscoped"),
    ],
)
async def test_issue_holds_back_cleanup_of(sync_service, engine, user_id, fake_provider, issues, kept):
    link_id = await _connect(sync_service, engine, fake_provider, user_id)

    fake_provider.result = _result(issues=issues)
    await sync_service.sync_link(link_id)

    assert _stored(engine, link_id) == _expected(kept)


async def test_pending_still_returned_is_kept_beside_held_back_accounts(sync_service, engine, user_id, fake_provider):
    link_id = await _connect(sync_service, engine, fake_provider, user_id)

    fake_provider.result = _result(transactions=[_transaction(B1, pending=True)], issues=[_issue(*A1)])
    await sync_service.sync_link(link_id)

    assert _stored(engine, link_id) == _expected([A1, B1])


@pytest.mark.parametrize("fetched", [(A2, B1, B3), (B1, B3)], ids=["account-missing", "connection-missing"])
async def test_issue_for_a_stored_account_not_fetched_holds_back_its_account_id(
    sync_service, engine, user_id, fake_provider, fetched
):
    link_id = await _connect(sync_service, engine, fake_provider, user_id)

    fake_provider.result = _result(fetched, issues=[_issue(*A1)])
    await sync_service.sync_link(link_id)

    # Accounts that weren't fetched are never cleaned up. Of the fetched ones, only B1 shares the account id.
    assert _stored(engine, link_id) == _expected((set(ACCOUNTS) - set(fetched)) | {B1})


async def test_issue_naming_the_old_connection_holds_back_the_account_under_its_new_one(
    sync_service, engine, user_id, fake_provider
):
    link_id = await _connect(sync_service, engine, fake_provider, user_id, (A1,))
    fake_provider.result = _result((B1,), [_transaction(B1, pending=True)])
    await sync_service.sync_link(link_id)
    both_stored = _expected([A1, B1], [A1])
    assert _stored(engine, link_id) == both_stored
    with Session(engine) as session:
        assert len(session.scalars(select(models.Account)).all()) == 2  # The old row is left over, not moved.

    fake_provider.result = _result((B1,), issues=[_issue(*A1)])
    await sync_service.sync_link(link_id)
    assert _stored(engine, link_id) == both_stored

    fake_provider.result = _result((B1,))
    await sync_service.sync_link(link_id)
    assert _stored(engine, link_id) == _expected([A1], [A1])


async def test_issue_naming_an_account_of_another_link_falls_back_to_its_account_id(
    sync_service, engine, user_id, fake_provider
):
    with Session(engine) as session:
        other = models.User(username="bob", password_hash="unused")
        session.add(other)
        session.commit()
        other_id = other.id
    elsewhere = ("CON-X", "ACT-1")
    other_link_id = await _connect(sync_service, engine, fake_provider, other_id, (elsewhere,))
    link_id = await _connect(sync_service, engine, fake_provider, user_id)

    fake_provider.result = _result(issues=[_issue(*elsewhere)])
    await sync_service.sync_link(link_id)

    assert _stored(engine, link_id) == _expected([A1, B1])
    assert _stored(engine, other_link_id) == _expected([elsewhere], [elsewhere])


async def test_delayed_new_account_does_not_hold_back_its_account_id_elsewhere(
    sync_service, engine, user_id, fake_provider, monkeypatch
):
    link_id = await _connect(sync_service, engine, fake_provider, user_id, (A1,))

    # CON-B appears with the same account id, but its older history can't be fetched.
    async def fetch(self, start, end=None) -> FetchResult:
        if start <= NOW - sync_module.INITIAL_HISTORY:
            raise ProviderUnavailableError("busy")
        return _result((A1, B1))

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        link = session.get_one(models.Link, link_id)
        assert link.last_sync_error is None
        assert len(link.sync_issues) == 1 and "New accounts are added" in link.sync_issues[0]
    assert _stored(engine, link_id) == _expected([], [A1])
