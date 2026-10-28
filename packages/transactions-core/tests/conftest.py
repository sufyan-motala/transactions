import pytest


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def v2_account_set() -> dict:
    """A SimpleFIN protocol v2 Account Set covering optional fields and pending transactions."""
    return {
        "errlist": [
            {"code": "con.auth", "msg": "Reauthenticate with Big Bank", "conn_id": "CON-1"},
        ],
        "connections": [
            {
                "conn_id": "CON-1",
                "name": "Big Bank (personal)",
                "org_id": "ORG-1",
                "org_url": "bigbank.example",
                "sfin_url": "https://sfin.example",
            },
        ],
        "accounts": [
            {
                "id": "ACT-1",
                "conn_id": "CON-1",
                "name": "Chequing",
                "currency": "CAD",
                "balance": "1500.25",
                "available-balance": "1400.00",
                "balance-date": 1767225600,
                "extra": {"account-open-date": 978360153},
                "transactions": [
                    {
                        "id": "TXN-1",
                        "posted": 1767139200,
                        "amount": "-33.29",
                        "description": "COFFEE SHOP #12",
                        "transacted_at": 1767052800,
                        "payee": "Coffee Shop",
                        "memo": "Latte",
                        "extra": {"category": "food"},
                    },
                    {
                        "id": "TXN-2",
                        "posted": 0,
                        "amount": "-10.00",
                        "description": "PENDING PURCHASE",
                        "pending": True,
                    },
                ],
            },
        ],
    }


@pytest.fixture
def v1_account_set() -> dict:
    """A SimpleFIN protocol v1 Account Set, with per-account organizations and string errors."""
    return {
        "errors": ["Connection to Old Bank may need attention"],
        "accounts": [
            {
                "org": {"domain": "oldbank.example", "sfin-url": "https://sfin.example", "name": "Old Bank"},
                "id": "ACT-9",
                "name": "Savings",
                "currency": "USD",
                "balance": "100",
                "balance-date": 1767225600,
                "transactions": [
                    {"id": "TXN-9", "posted": 1767139200, "amount": "5.00", "description": "Interest"},
                ],
            },
        ],
    }
