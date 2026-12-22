"""Contract tests of the SimpleFIN provider against SimpleFIN Bridge's public demo.

Opt-in: run with ``uv run pytest -m live``. They need ``SIMPLEFIN_DEMO_ACCESS_URL``, an access URL
claimed from a demo setup token (see https://beta-bridge.simplefin.org/info/developers), and are
skipped without it. The access URL embeds a password, so it is never printed, logged or put in an
assertion message.

They assert the contract (the real API parses into the neutral models), not specific values, since
the demo data changes. SimpleFIN Bridge expects at most about 24 requests a day per access URL, so
the whole module makes one ``/accounts`` request, shared by every test, plus one claim of a bogus
setup token.
"""

import asyncio
import base64
import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from transactions_core import FetchResult, InvalidSetupTokenError, SimpleFinProvider
from transactions_core.network import create_provider_transport

ACCESS_URL_ENV = "SIMPLEFIN_DEMO_ACCESS_URL"
TIMEOUT = httpx.Timeout(30.0)
WINDOW = timedelta(days=30)

pytestmark = pytest.mark.live


class LiveFetch:
    """The provider's result, and the raw Account Set it was parsed from."""

    def __init__(self, result: FetchResult, payload: dict[str, Any], start: datetime, end: datetime):
        self.result = result
        self.payload = payload
        self.start = start
        self.end = end


def _access_url() -> str:
    access_url = os.environ.get(ACCESS_URL_ENV, "").strip()
    if not access_url:
        pytest.skip(f"{ACCESS_URL_ENV} is not set; claim one from https://beta-bridge.simplefin.org/info/developers")
    return access_url


class CapturingTransport(httpx.AsyncBaseTransport):
    """Keeps a copy of each ``/accounts`` payload without consuming the body the provider streams.

    A response hook cannot do this: after ``aread()``, ``read_limited`` can no longer iterate the raw stream.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, payloads: list[dict[str, Any]]) -> None:
        self._inner = inner
        self._payloads = payloads

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        assert isinstance(response.stream, httpx.AsyncByteStream)
        try:
            body = b"".join([chunk async for chunk in response.stream])
        finally:
            await response.aclose()
        if request.url.path.endswith("/accounts") and response.is_success:
            self._payloads.append(json.loads(body))
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(body),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


@pytest.fixture(scope="module")
def live() -> LiveFetch:
    access_url = _access_url()
    payloads: list[dict[str, Any]] = []

    async def fetch() -> LiveFetch:
        end = datetime.now(UTC)
        start = end - WINDOW
        async with httpx.AsyncClient(
            timeout=TIMEOUT, transport=CapturingTransport(create_provider_transport(), payloads)
        ) as client:
            result = await SimpleFinProvider({"access_url": access_url}, client).fetch(start, end)
        assert len(payloads) == 1, "expected a single /accounts request for a window under 90 days"
        return LiveFetch(result, payloads[0], start, end)

    # Errors are re-raised without their cause chain or locals, so nothing can echo the access URL.
    try:
        return asyncio.run(fetch())
    except AssertionError:
        raise
    except Exception as e:
        raise RuntimeError(f"Live SimpleFIN fetch failed: {type(e).__name__}: {e}") from None


def _is_utc(moment: datetime) -> bool:
    return moment.tzinfo is not None and moment.utcoffset() == timedelta(0)


def test_fetch_returns_connections_accounts_and_transactions(live: LiveFetch):
    result = live.result
    assert result.connections, "the demo should have at least one connection"
    assert result.accounts, "the demo should have at least one account"
    assert result.transactions, f"the demo should have transactions in the last {WINDOW.days} days"


def test_no_unexpected_issues(live: LiveFetch):
    assert live.result.issues == []
    assert live.payload.get("errlist", []) == []
    assert live.payload.get("errors", []) == []


def test_connections_parse(live: LiveFetch):
    ids = [connection.id for connection in live.result.connections]
    assert all(isinstance(i, str) and i for i in ids)
    assert len(ids) == len(set(ids))
    for connection in live.result.connections:
        assert isinstance(connection.name, str) and connection.name


def test_accounts_parse(live: LiveFetch):
    connection_ids = {connection.id for connection in live.result.connections}
    keys = [(account.connection_id, account.id) for account in live.result.accounts]
    assert len(keys) == len(set(keys))
    for account in live.result.accounts:
        assert isinstance(account.id, str) and account.id
        assert account.connection_id in connection_ids
        assert isinstance(account.name, str) and account.name
        assert isinstance(account.currency, str) and account.currency
        assert isinstance(account.balance, Decimal)
        assert account.available_balance is None or isinstance(account.available_balance, Decimal)
        assert _is_utc(account.balance_date)


def test_transactions_parse(live: LiveFetch):
    accounts = {(account.connection_id, account.id) for account in live.result.accounts}
    keys = [(t.connection_id, t.account_id, t.id) for t in live.result.transactions]
    assert len(keys) == len(set(keys))
    for transaction in live.result.transactions:
        assert isinstance(transaction.id, str) and transaction.id
        assert (transaction.connection_id, transaction.account_id) in accounts
        assert isinstance(transaction.amount, Decimal)
        assert transaction.amount.is_finite()
        assert isinstance(transaction.description, str)
        assert isinstance(transaction.pending, bool)
        for moment in (transaction.posted_at, transaction.transacted_at):
            assert moment is None or _is_utc(moment)
        if not transaction.pending:
            assert transaction.posted_at is not None


def test_posted_transactions_fall_in_the_requested_window(live: LiveFetch):
    # A day of slack either side: the bridge filters on its own notion of the date.
    slack = timedelta(days=1)
    for transaction in live.result.transactions:
        if transaction.posted_at is not None:
            assert live.start - slack <= transaction.posted_at <= live.end + slack


def test_parser_keeps_every_account_and_transaction_the_api_sent(live: LiveFetch):
    """Extra or unknown fields in the real response must not make the parser drop records."""
    raw_accounts = live.payload["accounts"]
    assert len(live.result.accounts) == len(raw_accounts)
    raw_counts = Counter({a["id"]: len(a.get("transactions", [])) for a in raw_accounts})
    parsed_counts = Counter(t.account_id for t in live.result.transactions)
    assert +parsed_counts == +raw_counts


@pytest.mark.anyio
async def test_invalid_setup_token_is_rejected_without_leaking_it():
    secret = "NOT-A-REAL-TOKEN-transactions-live-test"
    claim_url = f"https://beta-bridge.simplefin.org/simplefin/claim/{secret}"
    token = base64.b64encode(claim_url.encode()).decode()

    async with httpx.AsyncClient(timeout=TIMEOUT, transport=create_provider_transport()) as client:
        with pytest.raises(InvalidSetupTokenError) as excinfo:
            await SimpleFinProvider.connect(token, client)

    message = f"{excinfo.value} {excinfo.value!r}"
    for leaked in (secret, claim_url, token):
        assert leaked not in message


@pytest.mark.anyio
async def test_malformed_setup_token_is_rejected_before_any_request():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for a malformed token")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        with pytest.raises(InvalidSetupTokenError) as excinfo:
            await SimpleFinProvider.connect("this is not base64!", client)
    assert "this is not base64" not in str(excinfo.value)
