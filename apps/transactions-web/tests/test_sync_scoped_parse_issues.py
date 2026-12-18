"""A record SimpleFIN sent malformed keeps pending transactions only in the account it belongs to.

Feeds real ``parse_account_set`` output through the fake provider, so the sync sees exactly the
issue scopes the parser produces. No network: the payloads are built here.
"""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
POSTED = int(datetime(2026, 10, 27, tzinfo=UTC).timestamp())


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


def _transaction(transaction_id: str, *, pending: bool = False) -> dict[str, Any]:
    return {
        "id": transaction_id,
        "posted": 0 if pending else POSTED,
        "amount": "-10.00",
        "description": f"Purchase {transaction_id}",
        **({"pending": True} if pending else {}),
    }


def _account(account_id: str, transactions: Any) -> dict[str, Any]:
    return {
        "id": account_id,
        "conn_id": "CON-1",
        "name": f"Account {account_id}",
        "currency": "CAD",
        "balance": "100.00",
        "balance-date": POSTED,
        "transactions": transactions,
    }


def _account_set(*accounts: dict[str, Any]) -> dict[str, Any]:
    return {
        "errlist": [],
        "connections": [
            {"conn_id": "CON-1", "name": "Big Bank", "org_id": "ORG-1", "sfin_url": "https://sfin.example"}
        ],
        "accounts": list(accounts),
    }


def _stored(engine) -> set[str]:
    with Session(engine) as session:
        return set(session.scalars(select(Transaction.external_id)))


def _link_id(engine) -> int:
    with Session(engine) as session:
        return session.scalars(select(Link.id)).one()


async def _connect_with_pending_in_both_accounts(sync_service, engine, user_id, fake_provider) -> None:
    fake_provider.result = parse_account_set(
        _account_set(
            _account("ACT-A", [_transaction("A-POSTED"), _transaction("A-PENDING", pending=True)]),
            _account("ACT-B", [_transaction("B-POSTED"), _transaction("B-PENDING", pending=True)]),
        )
    )
    await sync_service.connect(user_id, "fake", "token")
    assert _stored(engine) == {"A-POSTED", "A-PENDING", "B-POSTED", "B-PENDING"}


@pytest.mark.parametrize(
    "a_transactions",
    [
        [_transaction("A-POSTED"), {"id": "A-BROKEN", "amount": "not-a-number"}],
        "not a list",
        None,
    ],
    ids=["malformed-transaction", "string-transactions", "null-transactions"],
)
async def test_malformed_record_in_one_account_still_prunes_the_others(
    sync_service, engine, user_id, fake_provider, a_transactions
):
    await _connect_with_pending_in_both_accounts(sync_service, engine, user_id, fake_provider)

    # Both pending transactions vanished; ACT-A's list is (possibly) incomplete.
    result = parse_account_set(
        _account_set(_account("ACT-A", a_transactions), _account("ACT-B", [_transaction("B-POSTED")]))
    )
    assert [(i.code, i.connection_id, i.account_id) for i in result.issues] == [(INVALID_DATA_CODE, "CON-1", "ACT-A")]
    fake_provider.result = result
    assert await sync_service.sync_link(_link_id(engine)) is True

    stored = _stored(engine)
    assert "B-PENDING" not in stored
    assert {"A-POSTED", "A-PENDING", "B-POSTED"} <= stored


async def test_skipped_account_keeps_its_pending_and_others_are_pruned(sync_service, engine, user_id, fake_provider):
    await _connect_with_pending_in_both_accounts(sync_service, engine, user_id, fake_provider)

    broken = _account("ACT-A", [_transaction("A-POSTED")])
    broken["balance"] = "not-a-number"
    result = parse_account_set(_account_set(broken, _account("ACT-B", [_transaction("B-POSTED")])))
    assert [(i.connection_id, i.account_id) for i in result.issues] == [(None, "ACT-A")]
    fake_provider.result = result
    assert await sync_service.sync_link(_link_id(engine)) is True

    assert _stored(engine) == {"A-POSTED", "A-PENDING", "B-POSTED"}


async def test_unscoped_top_level_problem_still_keeps_every_pending(sync_service, engine, user_id, fake_provider):
    await _connect_with_pending_in_both_accounts(sync_service, engine, user_id, fake_provider)

    payload = _account_set(
        _account("ACT-A", [_transaction("A-POSTED")]),
        _account("ACT-B", [_transaction("B-POSTED")]),
    )
    payload["connections"] = "not a list"
    result = parse_account_set(payload)
    assert [(i.connection_id, i.account_id) for i in result.issues] == [(None, None)]
    fake_provider.result = result
    assert await sync_service.sync_link(_link_id(engine)) is True

    assert _stored(engine) == {"A-POSTED", "A-PENDING", "B-POSTED", "B-PENDING"}


async def test_without_issues_vanished_pending_is_pruned_everywhere(sync_service, engine, user_id, fake_provider):
    """Control: the parsed payloads above prune normally when nothing is malformed."""
    await _connect_with_pending_in_both_accounts(sync_service, engine, user_id, fake_provider)

    fake_provider.result = parse_account_set(
        _account_set(_account("ACT-A", [_transaction("A-POSTED")]), _account("ACT-B", [_transaction("B-POSTED")]))
    )
    assert await sync_service.sync_link(_link_id(engine)) is True

    assert _stored(engine) == {"A-POSTED", "B-POSTED"}
