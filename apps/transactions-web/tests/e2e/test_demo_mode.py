"""Public demo mode: visitors get a sandbox with sample data, without an account."""

import re

import pytest
from playwright.sync_api import Page, expect

BANNER = "Demo with sample data. Resets after 24 hours."


@pytest.fixture
def sandbox_url(demo_server) -> str:
    return demo_server.url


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
