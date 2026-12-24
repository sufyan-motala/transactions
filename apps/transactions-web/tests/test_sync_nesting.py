"""Absurdly nested ``extra`` data from a provider must not stop a sync from being stored."""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core.providers.simplefin.parsing import MAX_EXTRA_DEPTH, parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Account, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


def _nested(containers: int) -> Any:
    """None inside alternating lists and objects, a list innermost. Built without recursion."""
    value: Any = None
    for index in range(containers):
        value = {"k": value} if index % 2 else [value]
    return value


def _account_set(depth: int) -> dict[str, Any]:
    posted = 1761480000
    return {
        "errlist": [],
        "connections": [{"conn_id": "CON-1", "name": "Big Bank", "org_id": "ORG-1"}],
        "accounts": [
            {
                "id": "ACT-1",
                "conn_id": "CON-1",
                "name": "Chequing",
                "currency": "CAD",
                "balance": "100.00",
                "balance-date": posted,
                "extra": {"deep": _nested(depth), "kind": "personal"},
                "transactions": [
                    {
                        "id": "TXN-1",
                        "posted": posted,
                        "amount": "-12.50",
                        "description": "Pizza",
                        "extra": {"deep": _nested(depth), "category": "food"},
                    },
                    {"id": "TXN-2", "posted": posted, "amount": "-1.00", "description": "Coffee"},
                ],
            }
        ],
    }


@pytest.mark.parametrize("depth", [1101, 20001])
async def test_deeply_nested_extra_is_stored_capped(sync_service, engine, user_id, fake_provider, depth):
    fake_provider.result = parse_account_set(_account_set(depth))

    await sync_service.connect(user_id, "fake", "token")
    await sync_service.sync_link(_link_id(engine))

    # An odd depth starts with a list, as does the capped value: the extra object itself is the first level.
    capped = _nested(MAX_EXTRA_DEPTH - 1)
    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        assert link.last_sync_error is None
        assert link.last_synced_at == NOW
        assert session.scalars(select(Account)).one().extra == {"deep": capped, "kind": "personal"}
        transactions = {row.external_id: row for row in session.scalars(select(Transaction))}
        assert transactions.keys() == {"TXN-1", "TXN-2"}
        assert transactions["TXN-1"].description == "Pizza"
        assert transactions["TXN-1"].extra == {"deep": capped, "category": "food"}
        assert transactions["TXN-2"].extra == {}


def _link_id(engine) -> int:
    with Session(engine) as session:
        return session.scalars(select(Link)).one().id
