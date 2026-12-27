"""Adding a connection and syncing it from the dashboard.

Outside demo mode only real providers (SimpleFIN) can be connected, and a real
connect would need the network, so a successful connect runs against the
demo-mode server: its sample-data provider never leaves the process.
"""

import asyncio
import base64
import re
import threading

import pytest
from playwright.sync_api import Page, Route, expect

from transactions_core import FetchResult, InvalidSetupTokenError
from transactions_core.providers.simplefin import SimpleFinProvider

MONTH = re.compile(r"^[A-Z][a-z]+ \d{4}$")


@pytest.fixture
def sandbox_url(demo_server) -> str:
    return demo_server.url


def _link_cards(page: Page):
    return page.locator(".link-card")


def _expect_months(page: Page) -> None:
    """Transactions are listed under month headings, each heading with its own list."""
    toggles = page.locator("[data-month-toggle]")
    expect(toggles.first).to_be_visible()
    month = (toggles.first.get_attribute("data-month-toggle") or "").strip()
    # Shown uppercased by CSS; the label itself is "December 2026".
    expect(toggles.first.locator("[data-month-name]")).to_have_text(month)
    assert MONTH.match(month), month
    month_list = page.get_by_role("list", name=f"{month} transactions")
    expect(month_list.get_by_role("listitem").first).to_be_visible()
    expect(month_list.get_by_role("listitem").first.locator("time")).to_be_visible()


# --- Outside demo mode ------------------------------------------------------------------------


def test_picker_offers_only_real_providers(page: Page, live_server, register) -> None:
    register()
    page.get_by_role("link", name="Add Connection").click()
    expect(page).to_have_url(f"{live_server.url}/settings")
    expect(page.get_by_text("No connections yet. Add one above.")).to_be_visible()
    expect(page.get_by_role("link", name=re.compile("SimpleFIN"))).to_be_visible()
    expect(page.get_by_role("link", name=re.compile("Demo Bank"))).to_have_count(0)


def test_connect_form_loads_in_place_and_back(page: Page, live_server, register) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    page.get_by_role("link", name=re.compile("SimpleFIN")).click()
    # Swapped in by HTMX: still on the settings page.
    expect(page.get_by_label("Setup Token")).to_be_visible()
    expect(page).to_have_url(f"{live_server.url}/settings")
    page.get_by_role("link", name="Choose another provider").click()
    expect(page.get_by_text("Choose how to connect your bank:")).to_be_visible()
    expect(page.get_by_label("Setup Token")).to_have_count(0)


@pytest.mark.parametrize(
    ("token", "message"),
    [
        ("not a setup token!", "The setup token is not valid. Copy the full token from your SimpleFIN provider."),
        (
            base64.b64encode(b"http://insecure.example/claim").decode(),
            "The setup token does not point to a secure (HTTPS) server.",
        ),
    ],
)
def test_invalid_setup_token_shows_error(page: Page, live_server, register, token: str, message: str) -> None:
    register()
    page.goto(f"{live_server.url}/connect/simplefin")
    expect(page.get_by_role("heading", name="Add Connection")).to_be_visible()
    page.get_by_label("Setup Token").fill(token)
    page.get_by_role("button", name="Connect").click()

    expect(page).to_have_url(f"{live_server.url}/connect/simplefin")
    expect(page.get_by_role("alert")).to_have_text(f"Could not connect: {message}")
    # The form is still there to try again, and nothing was connected.
    expect(page.get_by_label("Setup Token")).to_be_visible()
    page.goto(f"{live_server.url}/settings")
    expect(page.get_by_text("No connections yet. Add one above.")).to_be_visible()


def test_error_toast_can_be_dismissed(page: Page, live_server, register) -> None:
    register()
    page.goto(f"{live_server.url}/connect/simplefin")
    page.get_by_label("Setup Token").fill("garbage")
    page.get_by_role("button", name="Connect").click()
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("Could not connect")
    alert.get_by_role("button", name="Dismiss").click()
    expect(alert).to_have_count(0)


def test_connecting_again_while_connecting_does_not_claim_the_token_twice(
    page: Page, live_server, register, monkeypatch
) -> None:
    claims: list[str] = []
    claiming, answer = threading.Event(), threading.Event()

    async def claim(token: str, client) -> dict[str, str]:
        claims.append(token)
        if len(claims) > 1:
            raise InvalidSetupTokenError("This setup token was already claimed or does not exist.")
        claiming.set()
        await asyncio.to_thread(answer.wait, 10)
        return {"access_url": "https://user:pass@bank.example/simplefin"}

    async def fetch(self, start, end=None) -> FetchResult:
        return FetchResult(connections=[], accounts=[], transactions=[], issues=[])

    monkeypatch.setattr(SimpleFinProvider, "connect", claim)
    monkeypatch.setattr(SimpleFinProvider, "fetch", fetch)
    register()
    page.goto(f"{live_server.url}/connect/simplefin")
    page.get_by_label("Setup Token").fill("token")
    box = page.get_by_role("button", name="Connect").bounding_box()
    assert box is not None
    # The mouse, because a locator's click would wait for the first one's navigation to finish.
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    try:
        page.mouse.click(x, y)
        assert claiming.wait(10)
        page.mouse.click(x, y)
        page.wait_for_timeout(500)  # Long enough for a second request to arrive.
    finally:
        answer.set()

    expect(page).to_have_url(f"{live_server.url}/settings")
    expect(_link_cards(page)).to_have_count(1)
    expect(page.get_by_role("alert")).to_have_count(0)
    assert claims == ["token"]


@pytest.mark.parametrize(
    ("second_token", "wait_ms"),
    [
        pytest.param("right", 0, id="another-token"),
        pytest.param("wrong", 10_000, id="same-token-later"),
    ],
)
def test_connecting_again_after_stopping(
    page: Page, live_server, register, monkeypatch, second_token: str, wait_ms: int
) -> None:
    claims: list[str] = []
    claiming, answer = threading.Event(), threading.Event()

    async def claim(token: str, client) -> dict[str, str]:
        claims.append(token)
        if len(claims) == 1:
            claiming.set()
            await asyncio.to_thread(answer.wait, 30)
        raise InvalidSetupTokenError("This setup token was already claimed or does not exist.")

    monkeypatch.setattr(SimpleFinProvider, "connect", claim)
    register()
    browser = page.context.new_cdp_session(page)
    page.clock.install()
    page.goto(f"{live_server.url}/connect/simplefin")
    page.get_by_label("Setup Token").fill("wrong")
    box = page.get_by_role("button", name="Connect").bounding_box()
    assert box is not None
    try:
        # The mouse, because a locator's click would wait for the navigation to finish.
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert claiming.wait(10)
        browser.send("Page.stopLoading")  # What the Stop button does.
        page.clock.run_for(wait_ms)

        page.get_by_label("Setup Token").fill(second_token)
        page.get_by_role("button", name="Connect").click()
        expect(page.get_by_role("alert")).to_contain_text("already claimed")
    finally:
        answer.set()

    assert claims == ["wrong", second_token]


# --- Demo mode: a provider that can really be connected -------------------------------------


def test_connect_sample_bank_then_sync(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/settings")
    expect(_link_cards(page)).to_have_count(1)

    # Choose the provider, then add it from the form loaded in place.
    page.get_by_role("link", name=re.compile("Demo Bank")).click()
    page.get_by_role("button", name="Add Sample Accounts").click()
    expect(page).to_have_url(f"{sandbox_url}/settings")
    expect(_link_cards(page)).to_have_count(2)
    new_card = _link_cards(page).nth(1)
    expect(new_card.get_by_text(re.compile(r"^Synced "))).to_be_visible()
    expect(new_card.get_by_text("Everyday Chequing")).to_be_visible()
    expect(new_card.get_by_text("Rewards Visa")).to_be_visible()

    page.get_by_role("link", name="Back").click()
    expect(page).to_have_url(f"{sandbox_url}/")
    _expect_months(page)

    # Hold the sync request, so its loading state can be seen.
    held: list[Route] = []
    page.route("**/sync", held.append)
    sync_button = page.get_by_role("button", name="Sync now")
    sync_button.click()
    expect(sync_button).to_have_class(re.compile(r"\bhtmx-request\b"))
    expect(sync_button).to_be_disabled()
    expect(sync_button.locator(".icon-spinner")).to_be_visible()
    assert len(held) == 1
    with page.expect_response("**/sync") as response:
        held[0].continue_()
    assert response.value.ok

    expect(sync_button).not_to_have_class(re.compile(r"\bhtmx-request\b"))
    expect(sync_button).to_be_enabled()
    expect(sync_button.locator(".icon-normal")).to_be_visible()
    expect(sync_button.locator(".icon-spinner")).to_be_hidden()
    expect(page.locator("#sync-status")).to_contain_text("Synced")
    _expect_months(page)
    # No problems, so no notice.
    expect(page.get_by_role("alert")).to_have_count(0)
    # Each month heading appears once, even after the list was replaced.
    names = [name.strip() for name in page.locator("[data-month-name]").all_text_contents()]
    assert len(names) == len(set(names)), names


def test_connect_form_as_its_own_page(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/connect/demo")
    expect(page.get_by_role("heading", name="Add Connection")).to_be_visible()
    page.get_by_role("button", name="Add Sample Accounts").click()
    expect(page).to_have_url(f"{sandbox_url}/settings")
    expect(_link_cards(page)).to_have_count(2)
