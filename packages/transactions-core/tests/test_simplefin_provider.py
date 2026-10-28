import base64
from datetime import UTC, datetime

import httpx
import pytest
import respx

from transactions_core import (
    AuthenticationError,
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


def _setup_token(url: str) -> str:
    return base64.b64encode(url.encode()).decode()


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def provider(client) -> SimpleFinProvider:
    return SimpleFinProvider({"access_url": ACCESS_URL}, client)


@respx.mock
async def test_connect_claims_access_url(client):
    route = respx.post(CLAIM_URL).respond(text=f"{ACCESS_URL}\n")

    credentials = await SimpleFinProvider.connect(f"  {_setup_token(CLAIM_URL)}\n", client)

    assert route.called
    assert credentials == {"access_url": ACCESS_URL}


@respx.mock
async def test_connect_reports_already_claimed_token(client):
    respx.post(CLAIM_URL).respond(403)

    with pytest.raises(InvalidSetupTokenError, match="already claimed"):
        await SimpleFinProvider.connect(_setup_token(CLAIM_URL), client)


@pytest.mark.parametrize(
    "token",
    ["not base64!", base64.b64encode(b"\xff\xfe").decode(), _setup_token("http://insecure.example/claim/x")],
)
async def test_connect_rejects_invalid_tokens(client, token):
    with pytest.raises(InvalidSetupTokenError):
        await SimpleFinProvider.connect(token, client)


@respx.mock
async def test_connect_rejects_access_url_without_credentials(client):
    respx.post(CLAIM_URL).respond(text="https://bridge.example/simplefin")

    with pytest.raises(ProviderUnavailableError):
        await SimpleFinProvider.connect(_setup_token(CLAIM_URL), client)


@respx.mock
async def test_fetch_authenticates_without_credentials_in_url(provider, v2_account_set):
    route = respx.get(ACCOUNTS_URL).respond(json=v2_account_set)

    result = await provider.fetch(START, end=datetime(2026, 2, 1, tzinfo=UTC))

    request = route.calls.last.request
    assert "s3cret" not in str(request.url)
    assert request.headers["Authorization"] == f"Basic {base64.b64encode(b'user:s3cret').decode()}"
    assert dict(request.url.params) == {
        "start-date": "1767225600",
        "end-date": "1769904000",
        "pending": "1",
        "version": "2",
    }
    assert [account.id for account in result.accounts] == ["ACT-1"]


@pytest.mark.parametrize(
    ("status", "error"),
    [(403, AuthenticationError), (402, ProviderError), (500, ProviderUnavailableError)],
)
@respx.mock
async def test_fetch_maps_http_errors(provider, status, error):
    respx.get(ACCOUNTS_URL).respond(status)

    with pytest.raises(error):
        await provider.fetch(START)


@respx.mock
async def test_fetch_errors_never_expose_credentials(provider):
    respx.get(ACCOUNTS_URL).mock(side_effect=httpx.ConnectError("boom"))

    with pytest.raises(ProviderUnavailableError) as exc_info:
        await provider.fetch(START)

    assert "s3cret" not in str(exc_info.value)
    assert "s3cret" not in str(exc_info.value.__cause__)


@respx.mock
async def test_fetch_rejects_non_json(provider):
    respx.get(ACCOUNTS_URL).respond(text="<html>")

    with pytest.raises(ProviderUnavailableError):
        await provider.fetch(START)


@pytest.mark.parametrize(
    "access_url", ["http://user:pw@insecure.example/simplefin", "https://no-creds.example/simplefin"]
)
async def test_fetch_rejects_invalid_stored_credentials(client, access_url):
    with pytest.raises(AuthenticationError):
        await SimpleFinProvider({"access_url": access_url}, client).fetch(START)


async def test_fetch_rejects_naive_datetimes(provider):
    with pytest.raises(ValueError, match="timezone-aware"):
        await provider.fetch(datetime(2026, 1, 1))
