"""Two banks can share a web host, so the host alone does not show that an account moved."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core.providers.simplefin.parsing import parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Account, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


def _account(amounts: dict[str, str]) -> dict:
    posted = int((NOW - timedelta(days=2)).timestamp())
    return {
        "id": "1",
        "name": "Savings",
        "currency": "CAD",
        "balance": "1",
        "balance-date": int(NOW.timestamp()),
        "transactions": [{"id": i, "amount": a, "description": i, "posted": posted} for i, a in amounts.items()],
    }


@pytest.mark.parametrize(
    ("org", "new_url"),
    [
        ({"id": "cuA.example", "url": "https://portal.example/cu-a"}, "https://portal.example/cu-b"),
        ({"domain": "portal.example", "url": "https://portal.example/?bank=a"}, "https://portal.example/?bank=b"),
        ({"sfin-url": "https://bridge.example/s"}, "https://bridge.example/b"),
    ],
    ids=["paths", "queries", "stand-in server url"],
)
async def test_another_bank_on_the_same_host_does_not_overwrite_history(
    sync_service, engine, user_id, fake_provider, org, new_url
):
    old = {**_account({"T1": "-100.00"}), "org": org}
    fake_provider.result = parse_account_set({"errors": [], "accounts": [old]})
    await sync_service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()

    connection = {"conn_id": "CON-1", "name": "Other", "org_id": "cuB", "org_url": new_url}
    new = {**_account({"T1": "-999.00"}), "conn_id": "CON-1"}
    result = parse_account_set({"errlist": [], "connections": [connection], "accounts": [new]})
    fake_provider.result = replace(result)
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        assert len(session.scalars(select(Account.id)).all()) == 2
        amounts = session.scalars(select(Transaction.amount)).all()
    assert sorted(amounts) == [Decimal("-999.00"), Decimal("-100.00")]
