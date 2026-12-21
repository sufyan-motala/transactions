"""Runs the provider contract (``provider_contract.py``) against every registered provider.

To add a provider, add its ``ProviderAdapter`` to ``ADAPTERS``; the contract
fails for any registered provider without one.
"""

import base64
import copy
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx

from transactions_core import DemoProvider, SimpleFinProvider

if TYPE_CHECKING:
    from provider_contract import ProviderAdapter, ProviderContract, strings
else:
    # pytest's importlib import mode keeps tests/ off sys.path, so load the contract by its path.
    _spec = importlib.util.spec_from_file_location(
        "provider_contract", Path(__file__).with_name("provider_contract.py")
    )
    _contract = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _contract
    _spec.loader.exec_module(_contract)
    ProviderAdapter, ProviderContract = _contract.ProviderAdapter, _contract.ProviderContract
    strings = _contract.strings


def _epoch(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp())


# Demo Bank: generated data, no network.

DEMO = ProviderAdapter(
    provider=DemoProvider,
    setup_token="contract",
    start=datetime(2026, 11, 1, tzinfo=UTC),
    end=datetime(2026, 11, 15, 12, tzinfo=UTC),
    routes=None,
    invalid_setup_tokens=(),
    rejected_credentials={},
    account_extra={("demo-northern", "visa"): {"credit_limit": "5000.00"}},
    transaction_extra={("demo-maple", "chequing", "20261101-chequing-01"): {"category": "housing"}},
)


# SimpleFIN: recorded protocol v2 responses from a server that filters by the requested dates.

SIMPLEFIN_CLAIM_URL = "https://bridge.example/simplefin/claim/contract"
SIMPLEFIN_ACCESS_URL = "https://user:s3cret@bridge.example/simplefin"
SIMPLEFIN_ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"

SIMPLEFIN_ACCOUNT_SET: dict[str, Any] = {
    "errlist": [],
    "connections": [
        {"conn_id": "CON-1", "name": "Big Bank", "org_id": "ORG-1", "org_url": "bigbank.example", "sfin_url": "x"},
        {"conn_id": "CON-2", "name": "Card Co", "org_id": "ORG-2", "sfin_url": "x"},
    ],
    "accounts": [
        {
            "id": "ACT-1",
            "conn_id": "CON-1",
            "name": "Chequing",
            "currency": "CAD",
            "balance": "1500.25",
            "available-balance": "1400.00",
            "balance-date": _epoch(2026, 1, 31),
            "extra": {"account-open-date": 978360153},
            "transactions": [
                {
                    "id": "TXN-1",
                    "posted": _epoch(2026, 1, 15),
                    "transacted_at": _epoch(2026, 1, 14),
                    "amount": "-33.29",
                    "description": "COFFEE SHOP #12",
                    "payee": "Coffee Shop",
                    "memo": "Latte",
                    "extra": {"category": "food"},
                },
                {"id": "TXN-2", "posted": 0, "amount": "-10.00", "description": "PENDING PURCHASE", "pending": True},
                {"id": "TXN-3", "posted": _epoch(2025, 11, 10), "amount": "2500.00", "description": "PAYROLL"},
                {"id": "TXN-4", "posted": _epoch(2025, 9, 1), "amount": "-5.00", "description": "BEFORE THE WINDOW"},
            ],
        },
        {
            "id": "ACT-1",  # Account ids are unique only within a connection.
            "conn_id": "CON-2",
            "name": "Visa",
            "currency": "CAD",
            "balance": "-250.00",
            "balance-date": _epoch(2026, 1, 31),
            "transactions": [
                {
                    "id": "TXN-1",
                    "posted": _epoch(2026, 1, 20),
                    "amount": "-250.00",
                    "description": "HOTEL HOLD",
                    "pending": True,
                },
            ],
        },
    ],
}

SIMPLEFIN_PARTIAL_ACCOUNT_SET: dict[str, Any] = {
    **SIMPLEFIN_ACCOUNT_SET,
    "errlist": [{"code": "con.auth", "msg": "Reauthenticate with Card Co", "conn_id": "CON-2"}],
    "accounts": [
        {
            **SIMPLEFIN_ACCOUNT_SET["accounts"][0],
            "transactions": [
                *SIMPLEFIN_ACCOUNT_SET["accounts"][0]["transactions"],
                {"id": "TXN-BAD", "posted": _epoch(2026, 1, 16), "description": "NO AMOUNT"},
            ],
        },
    ],
}


# Half an emoji, as a JSON escape decodes it: a str that UTF-8 cannot encode.
LONE = json.loads('"\\ud83d"')
REPLACEMENT = "\ufffd"

SIMPLEFIN_SURROGATE_ACCOUNT_SET: dict[str, Any] = {
    "errlist": [
        {"code": f"con.auth{LONE}", "msg": f"Reauthenticate {LONE}", "conn_id": f"CON-{LONE}"},
        {"code": "gen.", "msg": "Account hiccup", "conn_id": "CON-1", "account_id": f"ACT-{LONE}"},
    ],
    "connections": [
        {
            "conn_id": "CON-1",
            "name": f"Big Bank {LONE}",
            "org_id": "ORG-1",
            "org_url": f"bigbank.example/{LONE}",
            "sfin_url": "x",
        },
        {"conn_id": f"CON-{LONE}", "name": "Bad connection id", "org_id": "ORG-2", "sfin_url": "x"},
    ],
    "accounts": [
        {
            "id": "ACT-1",
            "conn_id": "CON-1",
            "name": f"Chequing {LONE}",
            "currency": "CAD",
            "balance": "1500.25",
            "balance-date": _epoch(2026, 1, 31),
            "extra": {f"nick{LONE}name": f"Main {LONE}", "tags": [f"a{LONE}", {f"k{LONE}": f"v{LONE}"}]},
            "transactions": [
                {
                    "id": "TXN-1",
                    "posted": _epoch(2026, 1, 15),
                    "amount": "-33.29",
                    "description": f"PIZZA {LONE}",
                    "payee": f"Pizza {LONE}",
                    "memo": f"{LONE} slice",
                    "extra": {f"category{LONE}": f"food{LONE}"},
                },
                {"id": "TXN-2", "posted": 0, "amount": "-10.00", "description": f"PENDING {LONE}", "pending": True},
                {"id": f"TXN-{LONE}", "posted": _epoch(2026, 1, 16), "amount": "-1.00", "description": "BAD ID"},
            ],
        },
        {
            "id": f"ACT-{LONE}",
            "conn_id": "CON-1",
            "name": "Bad account id",
            "currency": "CAD",
            "balance": "0",
            "balance-date": _epoch(2026, 1, 31),
            "transactions": [],
        },
        {
            "id": "ACT-2",
            "conn_id": f"CON-{LONE}",
            "name": "Under the bad connection",
            "currency": "CAD",
            "balance": "0",
            "balance-date": _epoch(2026, 1, 31),
            "transactions": [],
        },
    ],
}


def _simplefin_server(account_set: dict[str, Any]):
    """Routes for claiming the token and for ``/accounts``, honouring ``start-date`` and ``end-date``."""

    def accounts(request: httpx.Request) -> httpx.Response:
        start, end = int(request.url.params["start-date"]), int(request.url.params["end-date"])
        payload = copy.deepcopy(account_set)
        for account in payload["accounts"]:
            account["transactions"] = [
                transaction
                for transaction in account["transactions"]
                if not transaction["posted"] or start <= transaction["posted"] < end
            ]
        # ASCII-escaped like a real server's JSON, so lone surrogates travel as "\\ud83d" escapes.
        return httpx.Response(200, content=json.dumps(payload), headers={"Content-Type": "application/json"})

    def routes(router: respx.Router) -> None:
        router.post(SIMPLEFIN_CLAIM_URL).respond(text=SIMPLEFIN_ACCESS_URL)
        router.get(SIMPLEFIN_ACCOUNTS_URL).mock(side_effect=accounts)

    return routes


def _simplefin_rejecting(router: respx.Router) -> None:
    router.get(SIMPLEFIN_ACCOUNTS_URL).respond(403)


def _b64(text: str | bytes) -> str:
    return base64.b64encode(text.encode() if isinstance(text, str) else text).decode()


SIMPLEFIN = ProviderAdapter(
    provider=SimpleFinProvider,
    setup_token=_b64(SIMPLEFIN_CLAIM_URL),
    # Longer than one SimpleFIN request may span, so the fetch is split.
    start=datetime(2025, 10, 1, tzinfo=UTC),
    end=datetime(2026, 2, 1, tzinfo=UTC),
    routes=_simplefin_server(SIMPLEFIN_ACCOUNT_SET),
    invalid_setup_tokens=(
        "",
        "   ",
        "not base64!",
        "aHR0cHM6Ly9l\u2019eGFtcGxl",
        _b64(b"\xff\xfe"),
        _b64("http://user:s3cret@insecure.example/claim/x"),
    ),
    rejected_credentials={"access_url": SIMPLEFIN_ACCESS_URL},
    rejected_routes=_simplefin_rejecting,
    partial_failure=_simplefin_server(SIMPLEFIN_PARTIAL_ACCOUNT_SET),
    lone_surrogates=_simplefin_server(SIMPLEFIN_SURROGATE_ACCOUNT_SET),
    secrets=("s3cret",),
    account_extra={("CON-1", "ACT-1"): {"account-open-date": 978360153}},
    transaction_extra={("CON-1", "ACT-1", "TXN-1"): {"category": "food"}},
)


ADAPTERS = (DEMO, SIMPLEFIN)


class TestProviderContract(ProviderContract):
    adapters = ADAPTERS


def test_every_adapter_is_for_a_registered_provider():
    from transactions_core import PROVIDERS

    for adapter in ADAPTERS:
        assert PROVIDERS.get(adapter.provider.name) is adapter.provider, (
            f"Adapter for {adapter.provider.__name__} is stale: the provider is not registered under that name"
        )
    assert len({adapter.provider.name for adapter in ADAPTERS}) == len(ADAPTERS), "Two adapters for one provider"


def test_simplefin_surrogate_data_really_holds_lone_surrogates():
    with pytest.raises(UnicodeEncodeError):
        LONE.encode("utf-8")
    raw = [text for _, text in strings(SIMPLEFIN_SURROGATE_ACCOUNT_SET) if LONE in text]
    assert len(raw) >= 20, "The SimpleFIN surrogate data no longer exercises most fields"


@pytest.mark.anyio
async def test_simplefin_replaces_lone_surrogates_in_display_text():
    # The contract only demands valid text; this pins that SimpleFIN keeps the display text, replaced.
    result, _ = await TestProviderContract().fetch(SIMPLEFIN, SIMPLEFIN.lone_surrogates)

    assert [c.name for c in result.connections] == [f"Big Bank {REPLACEMENT}"]
    assert result.connections[0].institution_url == f"bigbank.example/{REPLACEMENT}"
    account = next(a for a in result.accounts if a.id == "ACT-1")
    assert account.name == f"Chequing {REPLACEMENT}"
    assert account.extra == {
        f"nick{REPLACEMENT}name": f"Main {REPLACEMENT}",
        "tags": [f"a{REPLACEMENT}", {f"k{REPLACEMENT}": f"v{REPLACEMENT}"}],
    }
    transactions = {t.id: t for t in result.transactions}
    assert sorted(transactions) == ["TXN-1", "TXN-2"]
    pizza = transactions["TXN-1"]
    assert (pizza.description, pizza.payee, pizza.memo) == (
        f"PIZZA {REPLACEMENT}",
        f"Pizza {REPLACEMENT}",
        f"{REPLACEMENT} slice",
    )
    assert pizza.extra == {f"category{REPLACEMENT}": f"food{REPLACEMENT}"}
    assert any(issue.message == f"Reauthenticate {REPLACEMENT}" for issue in result.issues)
