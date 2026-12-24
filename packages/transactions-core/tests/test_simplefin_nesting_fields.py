"""Deep nesting in fields that should be plain text, where ``str()`` of the value exhausts the stack."""

import base64
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from transactions_core.errors import ProviderUnavailableError
from transactions_core.providers.simplefin import provider as provider_module
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set
from transactions_core.providers.simplefin.provider import SimpleFinProvider


class TooDeep:
    """Stands in for a deeply nested list: the depth ``str()`` survives varies by machine."""

    def __str__(self) -> str:
        raise RecursionError


def account_set() -> dict[str, Any]:
    transactions = [
        {"id": id_, "posted": 1700000000, "amount": "-1.00", "description": "Coffee"} for id_ in ("first", "second")
    ]
    account = {"id": "a", "conn_id": "c", "name": "Chequing", "currency": "CAD", "balance": "1.00"}
    return {
        "errlist": [],
        "connections": [{"conn_id": "c", "name": "Bank", "org_id": "o"}],
        "accounts": [{**account, "balance-date": 1700000000, "transactions": transactions}],
    }


@pytest.mark.parametrize("field", ["id", "amount", "description", "payee", "memo"])
def test_nested_transaction_field_skips_only_that_transaction(field: str) -> None:
    payload = account_set()
    payload["accounts"][0]["transactions"][0][field] = TooDeep()

    result = parse_account_set(payload)

    assert [transaction.id for transaction in result.transactions] == ["second"]
    assert [(issue.code, issue.account_id) for issue in result.issues] == [(INVALID_DATA_CODE, "a")]


@pytest.mark.anyio
@respx.mock
async def test_nested_error_message_is_reported_as_a_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {**account_set(), "errlist": [{"code": "gen.", "msg": TooDeep()}]}
    monkeypatch.setattr(provider_module.json, "loads", lambda _: payload)
    password = base64.b64encode(b"fake").decode()
    respx.get(url__startswith="https://bridge.example/simplefin/accounts").respond(200, text="{}")

    async with httpx.AsyncClient() as client:
        provider = SimpleFinProvider({"access_url": f"https://user:{password}@bridge.example/simplefin"}, client)
        with pytest.raises(ProviderUnavailableError, match="nested too deeply") as error:
            await provider.fetch(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))

    assert password not in str(error.value)
