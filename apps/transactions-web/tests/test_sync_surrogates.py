"""A truncated emoji in provider data must not roll back the whole sync.

SQLite cannot encode a lone UTF-16 surrogate, so before the fix every attempt failed with
'An unexpected error occurred while syncing.' and stored nothing.
"""

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core.providers.simplefin.parsing import parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
REPLACEMENT = "\ufffd"

# Raw JSON text, so the escapes decode exactly as they would from a SimpleFIN response.
ACCOUNT_SET = r"""
{
  "errlist": [{"code": "con.note", "msg": "Heads up \ud83c", "conn_id": "CON-1"}],
  "connections": [{"conn_id": "CON-1", "name": "Big Bank \udf55", "org_id": "ORG-1"}],
  "accounts": [{
    "id": "ACT-1", "conn_id": "CON-1", "name": "Chequing \ud83c", "currency": "CAD",
    "balance": "100.00", "balance-date": 1761480000,
    "transactions": [
      {"id": "TXN-1", "posted": 1761480000, "amount": "-12.50", "description": "Pizza \ud83c",
       "payee": "Pizza \ud83c\udf55", "memo": "\udf55", "extra": {"tag\ud83c": ["x\udf55", 1]}},
      {"id": "TXN-\ud83c", "posted": 1761480000, "amount": "-1.00", "description": "Bad id"}
    ]
  }]
}
"""


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


async def test_lone_surrogates_are_stored_as_replacement_characters(sync_service, engine, user_id, fake_provider):
    fake_provider.result = parse_account_set(json.loads(ACCOUNT_SET))

    await sync_service.connect(user_id, "fake", "token")
    await sync_service.sync_link(_link_id(engine))

    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        assert link.last_sync_error is None
        assert link.last_synced_at == NOW
        assert session.scalars(select(Connection)).one().name == f"Big Bank {REPLACEMENT}"
        assert session.scalars(select(Account)).one().name == f"Chequing {REPLACEMENT}"
        [transaction] = session.scalars(select(Transaction)).all()
        assert transaction.external_id == "TXN-1"
        assert transaction.description == f"Pizza {REPLACEMENT}"
        assert transaction.payee == "Pizza \U0001f355"
        assert transaction.memo == REPLACEMENT
        assert transaction.extra == {f"tag{REPLACEMENT}": [f"x{REPLACEMENT}", 1]}


def _link_id(engine) -> int:
    with Session(engine) as session:
        return session.scalars(select(Link)).one().id
