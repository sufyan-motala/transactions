"""A request that fails says so: HTMX drops the response, so the page would seem to do nothing."""

import re

import pytest
from playwright.sync_api import Page, expect

PENDING = "Show pending transactions"
FIRST_ACCOUNT = "Show Everyday Chequing on the dashboard"


def _toast(page: Page):
    return page.locator("#toast-container [role=alert]")


@pytest.mark.parametrize(
    ("status", "message"),
    [(500, "Something went wrong. Please try again."), (None, "Could not reach the server.")],
    ids=["server error", "offline"],
)
def test_failed_switch_says_so_and_can_be_retried(
    page: Page, live_server, register, browser_errors: list[str], status: int | None, message: str
) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    page.route(
        "**/preferences/*", lambda route: route.abort() if status is None else route.fulfill(status=status, body="boom")
    )
    switch = page.get_by_role("switch", name=PENDING)
    switch.click()
    expect(_toast(page)).to_contain_text(message)
    expect(switch).to_have_attribute("aria-checked", "true")
    switch.click()
    expect(_toast(page)).to_have_count(1)

    page.get_by_role("button", name="Dismiss").click()
    expect(_toast(page)).to_have_count(0)
    page.unroute("**/preferences/*")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(_toast(page)).to_have_count(0)
    assert browser_errors  # Logged by the browser and htmx, as expected here.
    browser_errors.clear()


def test_switch_of_a_connection_removed_in_another_tab(page: Page, demo_server, browser_errors: list[str]) -> None:
    page.goto(f"{demo_server.url}/settings")
    other_tab = page.context.new_page()
    other_tab.goto(f"{demo_server.url}/settings")
    other_tab.on("dialog", lambda dialog: dialog.accept())
    other_tab.get_by_role("button", name="Disconnect").first.click()
    expect(other_tab.locator(".link-card")).to_have_count(0)

    page.get_by_role("switch", name=FIRST_ACCOUNT).click()

    expect(_toast(page)).to_contain_text("This no longer exists. Reload the page")
    assert browser_errors
    browser_errors.clear()


@pytest.mark.parametrize(
    ("status", "message"),
    [(500, "Something went wrong. Please try again."), (None, "Could not reach the server.")],
    ids=["server error", "offline"],
)
def test_switch_that_fails_after_its_card_was_replaced(
    page: Page, demo_server, browser_errors: list[str], status: int | None, message: str
) -> None:
    page.goto(f"{demo_server.url}/settings")
    card = page.locator(".link-card").first
    link_switch = card.get_by_role("switch").first
    account_switch = card.get_by_role("switch", name=FIRST_ACCOUNT)
    held = []
    page.route("**/links/*/visibility", held.append)
    with page.expect_request("**/links/*/visibility"):
        link_switch.click()
    # The second switch answers first and replaces the card, the first switch with it.
    old_card = card.element_handle()
    account_switch.click()
    expect(account_switch).to_have_attribute("aria-checked", "false")
    assert not old_card.evaluate("element => element.isConnected")
    expect(_toast(page)).to_have_count(0)

    if status is None:
        held[0].abort()
    else:
        held[0].fulfill(status=status, body="boom")

    expect(_toast(page)).to_have_count(1)
    expect(_toast(page)).to_contain_text(message)
    assert browser_errors
    browser_errors.clear()


@pytest.mark.parametrize("status", [502, 404])
def test_failed_sync_says_so_and_the_list_stays(
    page: Page, demo_server, browser_errors: list[str], status: int
) -> None:
    page.goto(demo_server.url)
    rows = page.locator("[data-month-row]")
    expect(rows.first).to_be_visible()
    count = rows.count()
    page.route("**/sync", lambda route: route.fulfill(status=status, body="no app here"))
    page.get_by_role("button", name="Sync now").click()

    expect(_toast(page)).to_contain_text("Something went wrong")
    expect(rows).to_have_count(count)
    expect(page.locator("#sync-btn")).not_to_have_class(re.compile("htmx-request"))
    assert browser_errors
    browser_errors.clear()


def test_error_toast_dismisses_itself(page: Page, live_server, register, browser_errors: list[str]) -> None:
    register()
    page.clock.install()
    page.goto(f"{live_server.url}/settings")
    page.route("**/preferences/*", lambda route: route.abort())
    page.get_by_role("switch", name=PENDING).click()
    expect(_toast(page)).to_have_count(1)
    page.clock.run_for(5_500)
    expect(_toast(page)).to_have_count(0)
    browser_errors.clear()


def test_provider_form_that_fails_to_load(page: Page, live_server, register, browser_errors: list[str]) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    page.route("**/connect/simplefin", lambda route: route.abort())
    page.get_by_role("link", name=re.compile("SimpleFIN")).click()
    expect(_toast(page)).to_contain_text("Could not reach the server.")
    browser_errors.clear()
