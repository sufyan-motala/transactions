"""Runs the provider contract (``provider_contract.py``) against every registered provider.

To add a provider, add its ``ProviderAdapter`` to ``ADAPTERS``; the contract
fails for any registered provider without one.
"""

import base64
import copy
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import respx

from transactions_core import DemoProvider, SimpleFinProvider

if TYPE_CHECKING:
    from provider_contract import ProviderAdapter, ProviderContract
else:
    # pytest's importlib import mode keeps tests/ off sys.path, so load the contract by its path.
    _spec = importlib.util.spec_from_file_location(
        "provider_contract", Path(__file__).with_name("provider_contract.py")
    )
    _contract = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = _contract
    _spec.loader.exec_module(_contract)
    ProviderAdapter, ProviderContract = _contract.ProviderAdapter, _contract.ProviderContract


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
        return httpx.Response(200, json=payload)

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
    invalid_setup_tokens=("not base64!", _b64(b"\xff\xfe"), _b64("http://user:s3cret@insecure.example/claim/x")),
    rejected_credentials={"access_url": SIMPLEFIN_ACCESS_URL},
    rejected_routes=_simplefin_rejecting,
    partial_failure=_simplefin_server(SIMPLEFIN_PARTIAL_ACCOUNT_SET),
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
