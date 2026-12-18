"""A SimpleFIN server is chosen by whoever pastes the setup token, so its responses are untrusted.

They must be read with a size cap: an endless or huge body must fail the request rather than
fill the app's memory.
"""

import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
import respx

from transactions_core import ProviderUnavailableError, SimpleFinProvider
from transactions_core.providers.simplefin import provider as simplefin

CLAIM_URL = "https://bridge.example/simplefin/claim/abc123"
ACCESS_URL = "https://user:pass@bridge.example/simplefin"
ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"
CHUNK = b"x" * 1024
CLAIM_LIMIT_BOUND = 1024 * 1024
"""Far more than any access URL; reading past it means the claim body is not capped."""

pytestmark = pytest.mark.anyio


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def router():
    """A router of this test's own, unaffected by routes other tests leave on respx's global one."""
    with respx.mock(assert_all_called=False) as router:
        yield router


def _endless(limit: int) -> AsyncIterator[bytes]:
    """A body that never ends, and fails the test if it is read far past ``limit``."""

    async def chunks() -> AsyncIterator[bytes]:
        sent = 0
        while True:
            if sent > 2 * limit:
                raise AssertionError("The response body was read far past its size limit")
            sent += len(CHUNK)
            yield CHUNK

    return chunks()


async def test_connect_refuses_an_oversized_claim_response(client, router):
    router.post(CLAIM_URL).mock(return_value=httpx.Response(200, content=_endless(CLAIM_LIMIT_BOUND)))
    token = base64.b64encode(CLAIM_URL.encode()).decode()

    with pytest.raises(ProviderUnavailableError, match="too large"):
        await SimpleFinProvider.connect(token, client)


async def test_fetch_refuses_an_oversized_account_set(client, router, monkeypatch):
    monkeypatch.setattr(simplefin, "MAX_ACCOUNTS_BYTES", 64 * 1024, raising=False)
    route = router.get(url__startswith=ACCOUNTS_URL).mock(
        side_effect=lambda request: httpx.Response(200, content=_endless(64 * 1024))
    )

    with pytest.raises(ProviderUnavailableError, match="too large"):
        await SimpleFinProvider({"access_url": ACCESS_URL}, client).fetch(datetime(2026, 1, 1, tzinfo=UTC))
    # Not transient: asking again would only download the same oversized body.
    assert route.call_count == 1


async def test_fetch_reads_an_account_set_within_the_limit(client, router):
    router.get(url__startswith=ACCOUNTS_URL).respond(json={"errlist": [], "connections": [], "accounts": []})

    result = await SimpleFinProvider({"access_url": ACCESS_URL}, client).fetch(datetime(2026, 1, 1, tzinfo=UTC))

    assert result.accounts == [] and result.issues == []
