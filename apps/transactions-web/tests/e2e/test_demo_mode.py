"""Public demo mode: visitors get a sandbox with sample data, without an account.

Every new browser context starts a sandbox, and the demo allows only a few per
client IP an hour. This module runs its own demo-mode server, rather than the
shared ``demo_server``, so its sandboxes don't use up other modules' allowance.
"""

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
from playwright.sync_api import Page, expect

from transactions_web.app import create_app
from transactions_web.config import Settings

BANNER = "Demo with sample data. Resets after 24 hours."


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
def sandbox_url(tmp_path_factory) -> Iterator[str]:
    for server in _serve(tmp_path_factory.mktemp("sandbox"), demo_mode=True):
        yield server.url


def _sandbox_name(page: Page, url: str) -> str:
    page.goto(f"{url}/settings")
    name = page.get_by_text(re.compile(r"^demo-[0-9a-f]+$"))
    expect(name).to_be_visible()
    return name.inner_text().strip()


def test_visitor_lands_in_a_sandbox_with_sample_data(page: Page, sandbox_url: str) -> None:
    page.goto(sandbox_url)
    # Signed in straight away, without a login page; the redirect carries the new-sandbox marker.
    expect(page).to_have_url(re.compile(rf"^{re.escape(sandbox_url)}/\?sandbox="))
    expect(page.get_by_text(BANNER)).to_be_visible()
    expect(page.get_by_role("link", name="View on GitHub")).to_have_attribute(
        "href", "https://github.com/sufyan-motala/transactions"
    )
    expect(page.get_by_role("heading", name="Transactions", level=1)).to_be_visible()
    expect(page.locator("#sync-status")).to_contain_text("Synced")
    expect(page.locator("[data-month-toggle]").first).to_be_visible()
    expect(page.locator("[data-month-row]").first).to_be_visible()
    expect(page.locator("#month-summary")).to_contain_text("spent")

    # The sandbox persists across page views: same user, same data.
    first = _sandbox_name(page, sandbox_url)
    expect(page.locator(".link-card")).to_have_count(1)
    expect(page.get_by_role("button", name="Reset demo")).to_be_visible()
    expect(page.get_by_role("button", name="Sign Out")).to_have_count(0)
    page.goto(sandbox_url)
    assert _sandbox_name(page, sandbox_url) == first


@pytest.mark.parametrize("path", ["/register", "/login"])
def test_accounts_are_unavailable(page: Page, sandbox_url: str, path: str) -> None:
    page.goto(f"{sandbox_url}{path}")
    expect(page).to_have_url(re.compile(rf"^{re.escape(sandbox_url)}/(\?|$)"))
    expect(page.get_by_role("heading", name="Transactions", level=1)).to_be_visible()
    expect(page.get_by_role("heading", name="Create Account")).to_have_count(0)
    expect(page.get_by_label("Password")).to_have_count(0)


def test_reset_demo_starts_a_fresh_sandbox(page: Page, sandbox_url: str) -> None:
    page.goto(sandbox_url)
    before = _sandbox_name(page, sandbox_url)

    # Change the sandbox, so the reset can be seen to undo it.
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Disconnect").click()
    expect(page.get_by_text("No connections yet. Add one above.")).to_be_visible()

    page.get_by_role("button", name="Reset demo").click()
    expect(page).to_have_url(re.compile(rf"^{re.escape(sandbox_url)}/"))
    expect(page.locator("[data-month-row]").first).to_be_visible()

    after = _sandbox_name(page, sandbox_url)
    assert after != before
    expect(page.locator(".link-card")).to_have_count(1)


def test_only_sample_data_can_be_connected(page: Page, sandbox_url: str, browser_errors: list[str]) -> None:
    page.goto(f"{sandbox_url}/settings")
    expect(page.get_by_role("link", name=re.compile("Demo Bank"))).to_be_visible()
    expect(page.get_by_role("link", name=re.compile("SimpleFIN"))).to_have_count(0)

    response = page.goto(f"{sandbox_url}/connect/simplefin")
    assert response is not None and response.status == 404
    browser_errors[:] = [e for e in browser_errors if "status of 404" not in e]


def test_connections_are_capped(page: Page, sandbox_url: str) -> None:
    page.goto(f"{sandbox_url}/settings")
    expect(page.locator(".link-card")).to_have_count(1)
    for count in (2, 3):
        page.goto(f"{sandbox_url}/connect/demo")
        page.get_by_role("button", name="Add Sample Accounts").click()
        expect(page.locator(".link-card")).to_have_count(count)

    page.goto(f"{sandbox_url}/connect/demo")
    page.get_by_role("button", name="Add Sample Accounts").click()
    expect(page).to_have_url(f"{sandbox_url}/settings")
    expect(page.get_by_role("alert")).to_have_text("The demo allows at most 3 connections.")
    expect(page.locator(".link-card")).to_have_count(3)
