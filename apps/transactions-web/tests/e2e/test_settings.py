"""The settings page: preferences, what shows on the dashboard, and disconnecting.

Preferences need only a user, so they run on a normal server. Links can only be
connected without the network in demo mode, so the link tests run on a demo-mode
server. Both are this module's own, so its registrations and sandboxes don't count
toward the per-IP limits (10 an hour each) that every module's tests share.
"""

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
from playwright.sync_api import Dialog, Page, expect

from transactions_web.app import create_app
from transactions_web.auth import RegisterThrottle
from transactions_web.config import Settings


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


def _switch(page: Page, name: str):
    return page.get_by_role("switch", name=name, exact=True)


def _rows(page: Page):
    return page.locator("[data-month-row]")


ACCOUNTS = ("Everyday Chequing", "High Interest Savings", "Rewards Visa")


def _show_only(page: Page, url: str, account: str) -> None:
    """Hides every sample account but ``account``, through the settings page."""
    page.goto(f"{url}/settings")
    for other in ACCOUNTS:
        if other != account:
            switch = _switch(page, f"Show {other} on the dashboard")
            switch.click()
            expect(switch).to_have_attribute("aria-checked", "false")
    expect(_switch(page, f"Show {account} on the dashboard")).to_have_attribute("aria-checked", "true")


# --- Preferences --------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["Show money in", "Show pending transactions"])
def test_preference_round_trips(page: Page, live_server, register, label: str) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    switch = _switch(page, label)
    expect(switch).to_have_attribute("aria-checked", "true")

    switch.click()
    expect(switch).to_have_attribute("aria-checked", "false")
    page.reload()
    expect(_switch(page, label)).to_have_attribute("aria-checked", "false")

    _switch(page, label).click()
    expect(_switch(page, label)).to_have_attribute("aria-checked", "true")
    page.reload()
    expect(_switch(page, label)).to_have_attribute("aria-checked", "true")


def test_preferences_are_per_user(page: Page, live_server, register) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    _switch(page, "Show money in").click()
    expect(_switch(page, "Show money in")).to_have_attribute("aria-checked", "false")

    page.get_by_role("button", name="Sign Out").click()
    register()
    page.goto(f"{live_server.url}/settings")
    expect(_switch(page, "Show money in")).to_have_attribute("aria-checked", "true")


def test_money_in_preference_filters_the_dashboard(page: Page, sandbox_url: str) -> None:
    # Sandboxes have random data; savings only ever receives (transfers in and interest), so
    # showing only savings gives a list that is all money in, whatever the seed.
    _show_only(page, sandbox_url, "High Interest Savings")
    page.goto(sandbox_url)
    expect(_rows(page).first).to_be_visible()
    expect(_rows(page).filter(has_not_text="Received")).to_have_count(0)

    page.goto(f"{sandbox_url}/settings")
    _switch(page, "Show money in").click()
    expect(_switch(page, "Show money in")).to_have_attribute("aria-checked", "false")

    page.goto(sandbox_url)
    expect(page.get_by_role("heading", name="No transactions to show")).to_be_visible()
    expect(_rows(page)).to_have_count(0)


# --- Visibility ---------------------------------------------------------------------------------


def test_hiding_a_link_hides_it_everywhere(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/settings")
    card = page.locator(".link-card")
    link_switch = _switch(page, "Show Demo Bank on the dashboard")
    account_switch = _switch(page, "Show Everyday Chequing on the dashboard")
    expect(link_switch).to_have_attribute("aria-checked", "true")
    expect(account_switch).to_be_enabled()

    link_switch.click()
    expect(link_switch).to_have_attribute("aria-checked", "false")
    expect(card.get_by_text("Hidden from the dashboard")).to_be_visible()
    # Everything under the link shows off and is locked.
    expect(account_switch).to_have_attribute("aria-checked", "false")
    expect(account_switch).to_be_disabled()
    expect(_switch(page, "Show Maple Leaf Bank on the dashboard")).to_be_disabled()

    page.reload()
    expect(_switch(page, "Show Demo Bank on the dashboard")).to_have_attribute("aria-checked", "false")
    page.get_by_role("link", name="Back").click()
    expect(page.get_by_role("heading", name="No transactions to show")).to_be_visible()
    expect(_rows(page)).to_have_count(0)

    page.get_by_role("link", name="Settings").first.click()
    _switch(page, "Show Demo Bank on the dashboard").click()
    expect(_switch(page, "Show Demo Bank on the dashboard")).to_have_attribute("aria-checked", "true")
    # Children keep their own setting, so they come back on.
    expect(_switch(page, "Show Everyday Chequing on the dashboard")).to_have_attribute("aria-checked", "true")
    expect(page.get_by_text("Hidden from the dashboard")).to_have_count(0)
    page.goto(sandbox_url)
    expect(_rows(page).first).to_be_visible()


def test_hiding_accounts_removes_only_their_transactions(page: Page, sandbox_url: str) -> None:
    _show_only(page, sandbox_url, "Rewards Visa")
    # Its siblings keep the setting they had, and the connections stay shown.
    expect(_switch(page, "Show Maple Leaf Bank on the dashboard")).to_have_attribute("aria-checked", "true")

    page.goto(sandbox_url)
    expect(_rows(page).first).to_be_visible()
    expect(_rows(page).filter(has_not_text="Rewards Visa · ")).to_have_count(0)

    page.goto(f"{sandbox_url}/settings")
    _switch(page, "Show Rewards Visa on the dashboard").click()
    expect(_switch(page, "Show Rewards Visa on the dashboard")).to_have_attribute("aria-checked", "false")
    page.goto(sandbox_url)
    expect(page.get_by_role("heading", name="No transactions to show")).to_be_visible()


# --- Disconnecting ------------------------------------------------------------------------------


def test_disconnect_asks_first_and_cancel_keeps_the_link(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/settings")
    messages: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", dismiss)
    page.get_by_role("button", name="Disconnect").click()
    expect(page.locator(".link-card")).to_have_count(1)
    assert messages == ["Disconnect and delete all of its data?"]
    page.reload()
    expect(page.locator(".link-card")).to_have_count(1)


def test_disconnect_deletes_the_link_and_its_data(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/settings")
    expect(page.locator(".link-card")).to_have_count(1)
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Disconnect").click()

    expect(page.get_by_text("No connections yet. Add one above.")).to_be_visible()
    expect(page.locator(".link-card")).to_have_count(0)
    page.get_by_role("link", name="Back").click()
    expect(page.get_by_role("heading", name="No connections")).to_be_visible()
    expect(page.get_by_role("button", name="Sync now")).to_have_count(0)
