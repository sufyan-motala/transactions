"""Adding a connection and syncing it from the dashboard.

Outside demo mode only real providers (SimpleFIN) can be connected, and a real
connect would need the network, so a successful connect runs against a demo-mode
server of this module's own: its sample-data provider never leaves the process.
The module has its own servers, rather than the shared ones, so its sandboxes and
registrations don't count toward the per-IP limits (10 an hour each) that every
module's tests share; ``live_server`` is overridden, and its register throttle is
reset before each test.
"""

import base64
import re
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from fastapi import FastAPI
from playwright.sync_api import Page, Route, expect

from transactions_web.app import create_app
from transactions_web.auth import RegisterThrottle
from transactions_web.config import Settings

MONTH = re.compile(r"^[A-Z][a-z]+ \d{4}$")


@dataclass
class _Server:
    url: str
    app: FastAPI


def _serve(path: Path, *, demo_mode: bool) -> Iterator[_Server]:
    """A server of this module's own (see the module docstring); mirrors the conftest's."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        secret_key="e2e-module-secret-key-that-is-long-enough",
        database_url=f"sqlite:///{path / 'e2e.db'}",
        timezone=ZoneInfo("America/Toronto"),
        sync_interval=None,
        sync_cooldown=timedelta(0),
        secure_cookies=False,
        demo_mode=demo_mode,
    )
    app = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("e2e server did not start")
        time.sleep(0.05)
    try:
        yield _Server(url=f"http://127.0.0.1:{port}", app=app)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture(scope="module")
def live_server(tmp_path_factory) -> Iterator[_Server]:
    """Overrides the shared server: it allows only 10 registrations per IP an hour in all."""
    yield from _serve(tmp_path_factory.mktemp("live"), demo_mode=False)


@pytest.fixture(autouse=True)
def _fresh_register_throttle(live_server: _Server) -> None:
    # Every test registers its own users, all from 127.0.0.1.
    live_server.app.state.register_throttle = RegisterThrottle()


@pytest.fixture(scope="module")
def sandbox_url(tmp_path_factory) -> Iterator[str]:
    for server in _serve(tmp_path_factory.mktemp("sandbox"), demo_mode=True):
        yield server.url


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
