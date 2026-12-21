"""POST /connect/simplefin with a setup token holding non-ASCII text.

A token pasted with a smart quote, accented letter, non-breaking space or emoji
must be refused like any other invalid token: a 303 back to the form with the
friendly "not valid" message, no outbound request, no stored link, and the
token never echoed in the message, the page or the logs.
"""

import base64
import json
import logging
from collections.abc import Callable

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from transactions_core.providers.simplefin import provider as simplefin_provider
from transactions_web import app as web_app
from transactions_web.db import create_db_engine
from transactions_web.models import Link

CLAIM_URL = "https://bridge.example.test/simplefin/claim/abc123"
ACCESS_URL = "https://user:s3cret@bridge.example.test/simplefin"
VALID_TOKEN = base64.b64encode(CLAIM_URL.encode()).decode()

NON_ASCII_TOKENS = {
    "smart_quote_inside": f"{VALID_TOKEN[:8]}\u2019{VALID_TOKEN[8:]}",
    "accented_inside": f"{VALID_TOKEN[:8]}\u00e9{VALID_TOKEN[8:]}",
    "nbsp_inside": f"{VALID_TOKEN[:8]}\u00a0{VALID_TOKEN[8:]}",
    "emoji_inside": f"{VALID_TOKEN[:8]}\U0001f600{VALID_TOKEN[8:]}",
    "smart_quotes_around": f"\u2018{VALID_TOKEN}\u2019",
    "nbsp_around": f"\u00a0{VALID_TOKEN}\u00a0",
    "ideographic_space_around": f"\u3000{VALID_TOKEN}\u3000",
    "leading_nbsp_only": f"\u00a0{VALID_TOKEN}",
    "trailing_ideographic_space_only": f"{VALID_TOKEN}\u3000",
    "entirely_non_ascii": "\u00e9\u00e8\u2019\u00fc\U0001f600\u4e2d\u6587",
    "entirely_non_ascii_whitespace": "\u00a0\u3000\u2003",
    "single_smart_quote": "\u2019",
}


@pytest.fixture
def outbound(monkeypatch) -> list[str]:
    """Records every outbound request and DNS check; answers like a SimpleFIN server, never the real network.

    Must be requested before ``client``: the app builds its transport when the TestClient starts.
    """
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.host}{request.url.path}")
        if request.method == "POST" and request.url.path == "/simplefin/claim/abc123":
            return httpx.Response(200, stream=httpx.ByteStream(ACCESS_URL.encode()))
        if request.method == "GET" and request.url.path == "/simplefin/accounts":
            return httpx.Response(
                200, stream=httpx.ByteStream(json.dumps({"errlist": [], "connections": [], "accounts": []}).encode())
            )
        return httpx.Response(404)

    async def no_dns(url: str | httpx.URL) -> None:
        calls.append(f"DNS {httpx.URL(url).host}")

    monkeypatch.setattr(web_app, "create_provider_transport", lambda: httpx.MockTransport(handler))
    monkeypatch.setattr(simplefin_provider, "ensure_public_url", no_dns)
    return calls


@pytest.fixture
def link_count(settings) -> Callable[[], int]:
    def count() -> int:
        engine = create_db_engine(settings.database_url)
        try:
            with Session(engine) as session:
                return session.scalar(select(func.count()).select_from(Link)) or 0
        finally:
            engine.dispose()

    return count


def _secret_fragments(token: str) -> list[str]:
    """Parts of the token that must never be echoed back: the token, its stripped form, its non-ASCII characters."""
    fragments = {token, token.strip()}
    fragments.update(ch for ch in token if not ch.isascii() and not ch.isspace())
    # Any long run of the Base64 body would give the claim URL away.
    if VALID_TOKEN[8:] in token:
        fragments.add(VALID_TOKEN[8:])
    return [f for f in fragments if f]


@pytest.mark.parametrize("token", NON_ASCII_TOKENS.values(), ids=NON_ASCII_TOKENS.keys())
def test_non_ascii_setup_token_is_refused_like_any_invalid_token(
    outbound, client, register, csrf, link_count, caplog, token
):
    register()
    caplog.set_level(logging.DEBUG)

    response = client.post("/connect/simplefin", data={"token": token, "csrf_token": csrf()}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/connect/simplefin"
    assert outbound == [], "a non-ASCII token must not reach DNS or the network"
    assert link_count() == 0

    page = client.get("/connect/simplefin")
    assert page.status_code == 200
    assert "not valid" in page.text
    for fragment in _secret_fragments(token):
        assert fragment not in page.text
        assert fragment not in caplog.text
        assert fragment not in json.dumps([r.getMessage() for r in caplog.records])


@pytest.mark.parametrize("token", NON_ASCII_TOKENS.values(), ids=NON_ASCII_TOKENS.keys())
def test_non_ascii_setup_token_is_refused_over_htmx_too(outbound, client, register, csrf, link_count, token):
    register()

    response = client.post(
        "/connect/simplefin",
        data={"token": token, "csrf_token": csrf()},
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert outbound == []
    assert link_count() == 0


def test_flash_for_non_ascii_token_matches_the_one_for_other_invalid_tokens(outbound, client, register, csrf):
    register()

    # The redirect target shows the flash once, so follow it by hand to read it.
    def flash_after_posting(token: str) -> str:
        response = client.post(
            "/connect/simplefin", data={"token": token, "csrf_token": csrf()}, follow_redirects=False
        )
        assert response.status_code == 303
        return client.get(response.headers["location"]).text

    plain_invalid = flash_after_posting("not base64!")
    non_ascii = flash_after_posting(NON_ASCII_TOKENS["smart_quote_inside"])

    message = "The setup token is not valid. Copy the full token from your SimpleFIN provider."
    assert message in plain_invalid
    assert message in non_ascii
    assert outbound == []


@pytest.mark.parametrize("padding", ["", "  ", "\t", "\n", " \r\n "], ids=repr)
def test_valid_ascii_token_with_surrounding_ascii_whitespace_still_connects(
    outbound, client, register, csrf, link_count, padding
):
    register()

    response = client.post(
        "/connect/simplefin",
        data={"token": f"{padding}{VALID_TOKEN}{padding}", "csrf_token": csrf()},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/settings"
    assert "POST bridge.example.test/simplefin/claim/abc123" in outbound
    assert link_count() == 1
