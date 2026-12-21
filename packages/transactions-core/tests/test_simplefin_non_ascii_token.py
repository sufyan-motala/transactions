"""SimpleFIN setup tokens holding non-ASCII text: refused without a request, and never leaked.

Complements test_mutation_simplefin_provider.py, which covers a single stray
character inside the token, with tokens that are entirely non-ASCII or have
non-ASCII only in their surrounding whitespace, and checks the whole exception
chain for the token.
"""

import base64

import httpx
import pytest
import respx

from transactions_core import InvalidSetupTokenError, ProviderError, SimpleFinProvider
from transactions_core.providers.simplefin import provider as simplefin_provider

CLAIM_URL = "https://bridge.example.test/simplefin/claim/abc123"
VALID_TOKEN = base64.b64encode(CLAIM_URL.encode()).decode()

TOKENS = {
    "smart_quote_inside": f"{VALID_TOKEN[:8]}\u2019{VALID_TOKEN[8:]}",
    "emoji_inside": f"{VALID_TOKEN[:8]}\U0001f600{VALID_TOKEN[8:]}",
    "nbsp_around": f"\u00a0{VALID_TOKEN}\u00a0",
    "ideographic_space_around": f"\u3000{VALID_TOKEN}\u3000",
    "em_space_leading": f"\u2003{VALID_TOKEN}",
    "nbsp_trailing": f"{VALID_TOKEN}\u00a0",
    "entirely_non_ascii": "\u00e9\u00e8\u2019\u00fc\U0001f600\u4e2d\u6587",
    "entirely_non_ascii_whitespace": "\u00a0\u3000",
    "lone_surrogate": f"{VALID_TOKEN}\ud800",
}

pytestmark = pytest.mark.anyio


@pytest.fixture
def no_dns(monkeypatch) -> list[str]:
    checked: list[str] = []

    async def record(url: str | httpx.URL) -> None:
        checked.append(str(url))

    monkeypatch.setattr(simplefin_provider, "ensure_public_url", record)
    return checked


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or any(current is s for s in seen):
            continue
        seen.append(current)
        pending.extend([current.__cause__, current.__context__])
    return seen


@pytest.mark.parametrize("token", TOKENS.values(), ids=TOKENS.keys())
async def test_non_ascii_token_is_refused_without_any_request(no_dns, token):
    with respx.mock(assert_all_called=False) as router:
        catch_all = router.route().respond(200, text="https://user:pw@bridge.example.test/simplefin")
        async with httpx.AsyncClient() as client:
            with pytest.raises(InvalidSetupTokenError, match="not valid") as caught:
                await SimpleFinProvider.connect(token, client)

    assert catch_all.call_count == 0
    assert no_dns == []
    assert isinstance(caught.value, ProviderError)


@pytest.mark.parametrize("token", TOKENS.values(), ids=TOKENS.keys())
async def test_non_ascii_token_is_absent_from_the_whole_exception_chain(no_dns, token):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500))) as client:
        with pytest.raises(InvalidSetupTokenError) as caught:
            await SimpleFinProvider.connect(token, client)

    fragments = {token, token.strip(), VALID_TOKEN[8:]} if VALID_TOKEN[8:] in token else {token, token.strip()}
    fragments.update(ch for ch in token if not ch.isascii() and not ch.isspace())
    for error in _chain(caught.value):
        rendered = f"{error!s}\n{error!r}\n{error.args!r}"
        for fragment in filter(None, fragments):
            assert fragment not in rendered, f"{type(error).__name__} leaks the setup token"


@pytest.mark.parametrize("padding", [" ", "\t", "\n", " \r\n "], ids=repr)
async def test_ascii_whitespace_around_a_valid_token_is_still_accepted(no_dns, padding):
    with respx.mock as router:
        claim = router.post(CLAIM_URL).respond(200, text="https://user:pw@bridge.example.test/simplefin")
        async with httpx.AsyncClient() as client:
            credentials = await SimpleFinProvider.connect(f"{padding}{VALID_TOKEN}{padding}", client)

    assert claim.call_count == 1
    assert credentials == {"access_url": "https://user:pw@bridge.example.test/simplefin"}
