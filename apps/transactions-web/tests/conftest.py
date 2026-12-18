import re
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar
from zoneinfo import ZoneInfo

import bcrypt
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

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
from transactions_core.security import Encryptor
from transactions_web import auth
from transactions_web.app import create_app
from transactions_web.config import Settings
from transactions_web.db import create_db_engine, run_migrations
from transactions_web.models import User
from transactions_web.sync import SyncService

SECRET_KEY = "test-secret-key-that-is-long-enough"
BALANCE_DATE = datetime(2026, 10, 1, tzinfo=UTC)


class FakeProvider(Provider):
    """Returns whatever the test sets as ``result``; raises it if it is an exception."""

    name = "fake"
    display_name = "Fake Bank"
    description = "A provider for tests."
    result: ClassVar[FetchResult | Exception]
    fetch_starts: ClassVar[list[datetime]]
    fetch_ends: ClassVar[list[datetime | None]]

    @classmethod
    async def connect(cls, setup_token: str, client: httpx.AsyncClient) -> Credentials:
        if setup_token == "bad":
            raise InvalidSetupTokenError("That setup token is not valid.")
        return {"token": setup_token}

    async def fetch(self, start: datetime, end: datetime | None = None) -> FetchResult:
        FakeProvider.fetch_starts.append(start)
        FakeProvider.fetch_ends.append(end)
        if isinstance(FakeProvider.result, Exception):
            raise FakeProvider.result
        return FakeProvider.result


def make_transaction(external_id: str, posted: datetime | None, amount: str = "-10.00", **fields) -> Transaction:
    return Transaction(
        id=external_id,
        connection_id="CON-1",
        account_id="ACT-1",
        amount=Decimal(amount),
        description=f"Purchase {external_id}",
        posted_at=posted,
        pending=posted is None,
        **fields,
    )


def make_result(transactions: list[Transaction], issues: list[FetchIssue] | None = None) -> FetchResult:
    return FetchResult(
        connections=[Connection(id="CON-1", name="Big Bank")],
        accounts=[
            Account(
                id="ACT-1",
                connection_id="CON-1",
                name="Chequing",
                currency="CAD",
                balance=Decimal("1500.25"),
                balance_date=BALANCE_DATE,
            )
        ],
        transactions=transactions,
        issues=issues or [],
    )


@pytest.fixture(name="make_transaction")
def make_transaction_fixture() -> Callable[..., Transaction]:
    return make_transaction


@pytest.fixture(name="make_result")
def make_result_fixture() -> Callable[..., FetchResult]:
    return make_result


FAST_BCRYPT_ROUNDS = 4
"""bcrypt's minimum cost. Its default, 12, makes each hash or check take a fifth of a second."""
_real_gensalt = bcrypt.gensalt
_FAST_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"dummy", _real_gensalt(FAST_BCRYPT_ROUNDS)).decode()


def _fast_gensalt(rounds: int = FAST_BCRYPT_ROUNDS, prefix: bytes = b"2b") -> bytes:
    return _real_gensalt(rounds, prefix)


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    """Hash passwords at bcrypt's minimum cost, so the many sign-ups and logins in tests stay fast.

    Only the default cost changes: hashes are still real bcrypt, checked by ``bcrypt.checkpw``, and
    callers that pass their own ``rounds`` keep it. The unknown-username dummy hash gets the same cost
    as the users' hashes, as in production.
    """
    monkeypatch.setattr(bcrypt, "gensalt", _fast_gensalt)
    monkeypatch.setattr(auth, "_DUMMY_PASSWORD_HASH", _FAST_DUMMY_PASSWORD_HASH)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake_provider(monkeypatch) -> type[FakeProvider]:
    monkeypatch.setitem(PROVIDERS, FakeProvider.name, FakeProvider)
    FakeProvider.result = make_result([])
    FakeProvider.fetch_starts = []
    FakeProvider.fetch_ends = []
    return FakeProvider


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        secret_key=SECRET_KEY,
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        timezone=ZoneInfo("America/Toronto"),
        sync_interval=None,
        sync_cooldown=timedelta(0),
        secure_cookies=False,
    )


@pytest.fixture
def engine(settings) -> Iterator[Engine]:
    engine = create_db_engine(settings.database_url)
    run_migrations(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def user_id(engine) -> int:
    with Session(engine) as session:
        user = User(username="alice", password_hash="unused")
        session.add(user)
        session.commit()
        return user.id


@pytest.fixture
async def sync_service(engine, fake_provider) -> AsyncIterator[SyncService]:
    async with httpx.AsyncClient() as client:
        yield SyncService(engine, Encryptor.from_secret(SECRET_KEY), client, cooldown=timedelta(minutes=15))


@pytest.fixture
def client(settings, fake_provider) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture
def csrf(client) -> Callable[[], str]:
    """Returns the CSRF token of the client's current session."""

    def token() -> str:
        match = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)
        assert match, "page has no CSRF token"
        return match.group(1)

    return token


@pytest.fixture
def register(client, csrf) -> Callable[[str], None]:
    """Registers and logs in a user."""

    def register(username: str = "alice") -> None:
        client.cookies.clear()
        response = client.post("/register", data={"username": username, "password": "password", "csrf_token": csrf()})
        assert response.status_code == 200, response.text

    return register
