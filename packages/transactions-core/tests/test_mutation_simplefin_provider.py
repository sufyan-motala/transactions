"""Pins SimpleFIN provider behaviour that mutation testing showed was untested.

The existing tests compare against the module's own constants, so changing a
constant (or a boundary next to one) went unnoticed. These use literal values.
"""

import base64
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from transactions_core import (
    AuthenticationError,
    Connection,
    InvalidSetupTokenError,
    ProviderError,
    ProviderUnavailableError,
    SimpleFinProvider,
)

CLAIM_URL = "https://bridge.example/simplefin/claim/abc123"
ACCESS_URL = "https://user:s3cret@bridge.example/simplefin"
ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"
START = datetime(2026, 1, 1, tzinfo=UTC)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def provider(client) -> SimpleFinProvider:
    return SimpleFinProvider({"access_url": ACCESS_URL}, client)


@respx.mock
async def test_retry_waits_are_two_then_ten_seconds(provider, v2_account_set, sleeps):
    route = respx.get(ACCOUNTS_URL).mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200, json=v2_account_set)]
    )

    await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 3
    assert sleeps == [2.0, 10.0]


@respx.mock
async def test_gives_up_after_three_attempts(provider, sleeps):
    route = respx.get(ACCOUNTS_URL).respond(503)

    with pytest.raises(ProviderUnavailableError, match="HTTP 503"):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 3


@respx.mock
async def test_retry_after_of_exactly_30_seconds_is_honoured(provider, v2_account_set, sleeps):
    respx.get(ACCOUNTS_URL).mock(
        side_effect=[httpx.Response(503, headers={"Retry-After": "30"}), httpx.Response(200, json=v2_account_set)]
    )

    await provider.fetch(START, START + timedelta(days=1))

    assert sleeps == [30.0]


@respx.mock
async def test_retry_after_of_31_seconds_is_not_waited_for(provider, sleeps):
    route = respx.get(ACCOUNTS_URL).respond(503, headers={"Retry-After": "31"})

    with pytest.raises(ProviderUnavailableError):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 1
    assert sleeps == []


@respx.mock
async def test_payment_required_is_not_reported_as_unavailable(provider, sleeps):
    """402 must not look like a transient outage (``ProviderUnavailableError``), which is handled as a partial fetch."""
    respx.get(ACCOUNTS_URL).respond(402)

    with pytest.raises(ProviderError, match="requires payment") as exc_info:
        await provider.fetch(START, START + timedelta(days=1))

    assert type(exc_info.value) is ProviderError


@respx.mock
async def test_rate_limit_says_requests_are_limited(provider, sleeps):
    route = respx.get(ACCOUNTS_URL).respond(429)

    with pytest.raises(ProviderUnavailableError, match="limiting requests"):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 1


@respx.mock
async def test_a_499_is_a_client_error_and_not_retried(provider, sleeps):
    route = respx.get(ACCOUNTS_URL).respond(499)

    with pytest.raises(ProviderUnavailableError, match="HTTP 499"):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 1
    assert sleeps == []


@respx.mock
async def test_403_is_an_authentication_error_not_payment(provider):
    respx.get(ACCOUNTS_URL).respond(403)

    with pytest.raises(AuthenticationError, match="rejected the stored credentials"):
        await provider.fetch(START, START + timedelta(days=1))


@respx.mock
async def test_fetch_returns_the_connections(provider, v2_account_set):
    respx.get(ACCOUNTS_URL).respond(json=v2_account_set)

    result = await provider.fetch(START, START + timedelta(days=1))

    assert result.connections == [
        Connection(id="CON-1", name="Big Bank (personal)", institution_id="ORG-1", institution_url="bigbank.example")
    ]


@respx.mock
async def test_fetch_merges_connections_across_windows(provider, v2_account_set):
    respx.get(ACCOUNTS_URL).respond(json=v2_account_set)

    result = await provider.fetch(START, START + timedelta(days=200))

    assert [connection.id for connection in result.connections] == ["CON-1"]


async def test_setup_token_with_characters_outside_base64_is_rejected(client):
    token = base64.b64encode(CLAIM_URL.encode()).decode()
    token = f"{token[:8]}*{token[8:]}"

    with pytest.raises(InvalidSetupTokenError, match="not valid"):
        await SimpleFinProvider.connect(token, client)


@pytest.mark.parametrize("stray", ["\u2019", "\u00e9", "\u00a0"])
async def test_setup_token_with_non_ascii_characters_is_rejected(client, stray):
    token = base64.b64encode(CLAIM_URL.encode()).decode()
    token = f"{token[:8]}{stray}{token[8:]}"

    with pytest.raises(InvalidSetupTokenError, match="not valid"):
        await SimpleFinProvider.connect(token, client)


@pytest.mark.parametrize("scheme", ["wss", "javascript", "zz"])
async def test_setup_token_must_point_to_https_exactly(client, scheme):
    token = base64.b64encode(f"{scheme}://bridge.example/claim".encode()).decode()

    with pytest.raises(InvalidSetupTokenError, match="HTTPS"):
        await SimpleFinProvider.connect(token, client)


@pytest.mark.parametrize("scheme", ["wss", "zz"])
async def test_stored_access_url_must_use_https_exactly(client, scheme):
    provider = SimpleFinProvider({"access_url": f"{scheme}://user:pw@bridge.example/simplefin"}, client)

    with pytest.raises(AuthenticationError):
        await provider.fetch(START, START + timedelta(days=1))
