import base64
import copy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from transactions_core import (
    AuthenticationError,
    BlockedAddressError,
    InvalidSetupTokenError,
    ProviderError,
    ProviderUnavailableError,
    SimpleFinProvider,
)
from transactions_core.providers.simplefin.provider import MAX_RETRY_AFTER, PARTIAL_FETCH_CODE, RETRY_DELAYS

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


@respx.mock(assert_all_called=False)
async def test_connect_refuses_claim_url_on_private_network(client, dns):
    dns["internal.example"] = ["169.254.169.254"]
    claim_url = "https://internal.example/latest/meta-data/"
    route = respx.post(claim_url).respond(text=ACCESS_URL)

    with pytest.raises(BlockedAddressError):
        await SimpleFinProvider.connect(_setup_token(claim_url), client)

    assert not route.called


@respx.mock
async def test_connect_refuses_access_url_on_private_network(client, dns):
    dns["internal.example"] = ["10.0.0.5"]
    respx.post(CLAIM_URL).respond(text="https://user:s3cret@internal.example/simplefin")

    with pytest.raises(BlockedAddressError) as exc_info:
        await SimpleFinProvider.connect(_setup_token(CLAIM_URL), client)

    assert "s3cret" not in str(exc_info.value)


@respx.mock(assert_all_called=False)
async def test_fetch_refuses_access_url_now_on_private_network(provider, dns, v2_account_set):
    dns["bridge.example"] = ["127.0.0.1"]
    route = respx.get(ACCOUNTS_URL).respond(json=v2_account_set)

    with pytest.raises(BlockedAddressError) as exc_info:
        await provider.fetch(START)

    assert not route.called
    assert "s3cret" not in str(exc_info.value)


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


@respx.mock
async def test_fetch_requests_at_most_90_days_at_a_time(provider, v2_account_set):
    """SimpleFIN Bridge caps longer requests, so long ranges are split into windows."""
    route = respx.get(ACCOUNTS_URL).respond(json=v2_account_set)
    end = START + timedelta(days=200)

    result = await provider.fetch(START, end)

    windows = [
        (int(call.request.url.params["start-date"]), int(call.request.url.params["end-date"])) for call in route.calls
    ]
    assert windows == [
        (_ts(end - timedelta(days=90)), _ts(end)),
        (_ts(end - timedelta(days=180)), _ts(end - timedelta(days=90))),
        (_ts(START), _ts(end - timedelta(days=180))),
    ]
    # Records repeated across windows are merged.
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    assert len(result.accounts) == len(result.issues) == 1


@respx.mock
async def test_fetch_keeps_newest_window_when_merging(provider, v2_account_set):
    newer = copy.deepcopy(v2_account_set)
    newer["accounts"][0]["balance"] = "999.99"
    respx.get(ACCOUNTS_URL).mock(
        side_effect=[httpx.Response(200, json=newer), httpx.Response(200, json=v2_account_set)]
    )

    result = await provider.fetch(START, START + timedelta(days=120))

    assert result.accounts[0].balance == Decimal("999.99")


@pytest.mark.parametrize("days", [0, 90])
@respx.mock
async def test_fetch_makes_one_request_for_up_to_90_days(provider, v2_account_set, days):
    route = respx.get(ACCOUNTS_URL).respond(json=v2_account_set)

    await provider.fetch(START, START + timedelta(days=days))

    assert route.call_count == 1


@respx.mock
async def test_fetch_defaults_end_to_now(provider, v2_account_set):
    route = respx.get(ACCOUNTS_URL).respond(json=v2_account_set)
    start = datetime.now(UTC) - timedelta(days=1)

    await provider.fetch(start)

    end_date = int(route.calls.last.request.url.params["end-date"])
    assert abs(end_date - datetime.now(UTC).timestamp()) < 60


@respx.mock
async def test_fetch_retries_transient_failures_with_backoff(provider, v2_account_set, sleeps):
    route = respx.get(ACCOUNTS_URL).mock(
        side_effect=[httpx.ConnectError("boom"), httpx.Response(503), httpx.Response(200, json=v2_account_set)]
    )

    result = await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 3
    assert sleeps == list(RETRY_DELAYS)
    assert [a.id for a in result.accounts] == ["ACT-1"]


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow"), httpx.Response(502), httpx.Response(500)]
)
@respx.mock
async def test_fetch_gives_up_after_bounded_retries(provider, sleeps, failure):
    route = respx.get(ACCOUNTS_URL).mock(side_effect=lambda request: _raise_or_return(failure))

    with pytest.raises(ProviderUnavailableError) as exc_info:
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == len(RETRY_DELAYS) + 1
    assert sleeps == list(RETRY_DELAYS)
    assert "s3cret" not in str(exc_info.value)


@respx.mock
async def test_fetch_timeout_has_its_own_message(provider):
    respx.get(ACCOUNTS_URL).mock(side_effect=httpx.ReadTimeout("slow"))

    with pytest.raises(ProviderUnavailableError, match="took too long"):
        await provider.fetch(START)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (403, AuthenticationError),
        (402, ProviderError),
        (400, ProviderUnavailableError),
        (429, ProviderUnavailableError),
    ],
)
@respx.mock
async def test_fetch_never_retries_auth_payment_client_or_rate_limit_errors(provider, sleeps, status, error):
    route = respx.get(ACCOUNTS_URL).respond(status, headers={"Retry-After": "1"})

    with pytest.raises(error):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 1
    assert sleeps == []


@respx.mock
async def test_fetch_honours_retry_after_up_to_a_limit(provider, v2_account_set, sleeps):
    respx.get(ACCOUNTS_URL).mock(
        side_effect=[
            httpx.Response(503, headers={"Retry-After": "20"}),
            httpx.Response(503, headers={"Retry-After": "0"}),
            httpx.Response(200, json=v2_account_set),
        ]
    )

    await provider.fetch(START, START + timedelta(days=1))

    assert sleeps == [20, RETRY_DELAYS[1]]


@respx.mock
async def test_fetch_does_not_wait_for_an_excessive_retry_after(provider, sleeps):
    route = respx.get(ACCOUNTS_URL).respond(503, headers={"Retry-After": str(int(MAX_RETRY_AFTER) + 1)})

    with pytest.raises(ProviderUnavailableError):
        await provider.fetch(START, START + timedelta(days=1))

    assert route.call_count == 1
    assert sleeps == []


@respx.mock
async def test_fetch_ignores_a_malformed_retry_after(provider, v2_account_set, sleeps):
    respx.get(ACCOUNTS_URL).mock(
        side_effect=[httpx.Response(503, headers={"Retry-After": "soon"}), httpx.Response(200, json=v2_account_set)]
    )

    await provider.fetch(START, START + timedelta(days=1))

    assert sleeps == [RETRY_DELAYS[0]]


@respx.mock
async def test_fetch_keeps_newer_windows_when_an_older_one_fails(provider, v2_account_set):
    """Newest first: the recent data is kept, and the gap is reported instead of failing the whole sync."""
    respx.get(ACCOUNTS_URL).mock(
        side_effect=lambda request: (
            httpx.Response(200, json=v2_account_set)
            if request.url.params["end-date"] == str(_ts(START + timedelta(days=200)))
            else httpx.Response(500)
        )
    )

    result = await provider.fetch(START, START + timedelta(days=200))

    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    gap = [issue for issue in result.issues if issue.code == PARTIAL_FETCH_CODE]
    assert len(gap) == 1
    assert gap[0].connection_id is None and gap[0].account_id is None
    assert "s3cret" not in gap[0].message


@respx.mock
async def test_fetch_fails_when_the_newest_window_fails(provider):
    respx.get(ACCOUNTS_URL).respond(500)

    with pytest.raises(ProviderUnavailableError):
        await provider.fetch(START, START + timedelta(days=200))


@respx.mock
async def test_fetch_fails_when_an_older_window_is_rejected(provider, v2_account_set):
    """Revoked access is not a partial result: the user must hear about it."""
    respx.get(ACCOUNTS_URL).mock(side_effect=[httpx.Response(200, json=v2_account_set), httpx.Response(403)])

    with pytest.raises(AuthenticationError):
        await provider.fetch(START, START + timedelta(days=200))


def _raise_or_return(outcome: httpx.Response | Exception) -> httpx.Response:
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def _ts(moment: datetime) -> int:
    return int(moment.timestamp())
