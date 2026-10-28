from datetime import UTC, datetime
from decimal import Decimal
from typing import ClassVar

import httpx
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import NoKeyringError
from typer.testing import CliRunner

from transactions_cli import config
from transactions_core import (
    Account,
    Connection,
    Credentials,
    FetchIssue,
    FetchResult,
    InvalidSetupTokenError,
    Provider,
    Transaction,
)
from transactions_core.providers.registry import PROVIDERS


class FakeProvider(Provider):
    name = "fake"
    display_name = "Fake Bank"
    description = "A provider for tests."
    received_credentials: ClassVar[list[Credentials]] = []

    @classmethod
    async def connect(cls, setup_token: str, client: httpx.AsyncClient) -> Credentials:
        if setup_token == "bad":
            raise InvalidSetupTokenError("That setup token is not valid.")
        return {"token": setup_token}

    async def fetch(self, start: datetime, end: datetime | None = None) -> FetchResult:
        FakeProvider.received_credentials.append(self.credentials)
        return FetchResult(
            connections=[Connection(id="CON-1", name="Big Bank")],
            accounts=[
                Account(
                    id="ACT-1",
                    connection_id="CON-1",
                    name="Chequing",
                    currency="CAD",
                    balance=Decimal("1500.25"),
                    available_balance=Decimal("1400.00"),
                    balance_date=datetime(2026, 10, 1, tzinfo=UTC),
                )
            ],
            transactions=[
                Transaction(
                    id="T1",
                    connection_id="CON-1",
                    account_id="ACT-1",
                    amount=Decimal("-33.29"),
                    description="COFFEE SHOP #12",
                    posted_at=datetime(2026, 10, 15, tzinfo=UTC),
                    payee="Coffee [Shop]",
                ),
                Transaction(
                    id="T2",
                    connection_id="CON-1",
                    account_id="ACT-1",
                    amount=Decimal("-5.00"),
                    description="PENDING PURCHASE",
                    posted_at=None,
                    pending=True,
                ),
            ],
            issues=[FetchIssue(code="con.auth", message="Reauthenticate with Big Bank")],
        )


class MemoryKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self):
        super().__init__()
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.passwords.get((service, username))

    def set_password(self, service, username, password):
        self.passwords[(service, username)] = password

    def delete_password(self, service, username):
        del self.passwords[(service, username)]


class UnavailableKeyring(MemoryKeyring):
    def get_password(self, service, username):
        raise NoKeyringError("No recommended backend was available")


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Point the config at a temporary directory and the keyring at memory."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv(config.KEY_ENV, raising=False)
    monkeypatch.setitem(PROVIDERS, FakeProvider.name, FakeProvider)
    FakeProvider.received_credentials = []

    original = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(original)


@pytest.fixture
def fake_provider() -> type[FakeProvider]:
    return FakeProvider


@pytest.fixture
def unavailable_keyring() -> None:
    keyring.set_keyring(UnavailableKeyring())


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()
