"""Signing up, in and out through the browser, and what a signed-out visitor can reach."""

import re
import uuid

import pytest
from playwright.sync_api import Page, expect

PASSWORD = "correct horse battery staple"


def _sign_in(page: Page, url: str, username: str, password: str = PASSWORD) -> None:
    page.goto(f"{url}/login")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign In").click()


def _sign_out(page: Page, url: str) -> None:
    page.goto(f"{url}/settings")
    page.get_by_role("button", name="Sign Out").click()
    expect(page).to_have_url(f"{url}/login")


def test_register_lands_on_empty_dashboard(page: Page, live_server, register) -> None:
    register()
    expect(page).to_have_url(f"{live_server.url}/")
    expect(page.get_by_role("heading", name="Transactions", level=1)).to_be_visible()
    expect(page.get_by_role("heading", name="No connections")).to_be_visible()
    expect(page.get_by_role("status").filter(has_text="Not synced yet")).to_be_visible()
    # Nothing to sync before the first connection.
    expect(page.get_by_role("button", name="Sync now")).to_have_count(0)


def test_register_link_and_login_link(page: Page, live_server) -> None:
    page.goto(f"{live_server.url}/login")
    page.get_by_role("link", name="Create one").click()
    expect(page).to_have_url(f"{live_server.url}/register")
    expect(page.get_by_role("heading", name="Create Account")).to_be_visible()
    page.get_by_role("link", name="Sign in").click()
    expect(page).to_have_url(f"{live_server.url}/login")
    expect(page.get_by_role("heading", name="Welcome Back")).to_be_visible()


def test_logout_then_login_again(page: Page, live_server, register) -> None:
    username = register()
    _sign_out(page, live_server.url)

    _sign_in(page, live_server.url, username)
    expect(page).to_have_url(f"{live_server.url}/")
    page.get_by_role("link", name="Settings").click()
    expect(page.get_by_text("Signed in as")).to_be_visible()
    expect(page.get_by_text(username, exact=True)).to_be_visible()


def test_wrong_password_shows_error_and_keeps_username(page: Page, live_server, register, browser_errors) -> None:
    username = register()
    _sign_out(page, live_server.url)

    _sign_in(page, live_server.url, username, "not the password")
    expect(page.get_by_role("alert")).to_have_text("Invalid username or password")
    expect(page).to_have_url(f"{live_server.url}/login")
    expect(page.get_by_label("Username")).to_have_value(username)
    expect(page.get_by_label("Password")).to_have_value("")
    # The 400 response is expected; Chromium logs it as a failed resource.
    browser_errors[:] = [e for e in browser_errors if "status of 400" not in e]

    # The form still works afterwards, with the right password.
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page).to_have_url(f"{live_server.url}/")


def test_unknown_user_gets_the_same_error(page: Page, live_server, browser_errors) -> None:
    _sign_in(page, live_server.url, f"nobody-{uuid.uuid4().hex[:8]}")
    expect(page.get_by_role("alert")).to_have_text("Invalid username or password")
    browser_errors[:] = [e for e in browser_errors if "status of 400" not in e]


def test_duplicate_username_is_refused(page: Page, live_server, register, browser_errors) -> None:
    username = register()
    _sign_out(page, live_server.url)

    page.goto(f"{live_server.url}/register")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Create Account").click()
    expect(page.get_by_role("alert")).to_have_text("Username is taken")
    expect(page).to_have_url(f"{live_server.url}/register")
    browser_errors[:] = [e for e in browser_errors if "status of 400" not in e]


def test_short_password_is_refused(page: Page, live_server, browser_errors) -> None:
    page.goto(f"{live_server.url}/register")
    page.get_by_label("Username").fill(f"user-{uuid.uuid4().hex[:8]}")
    page.get_by_label("Password").fill("short")
    page.get_by_role("button", name="Create Account").click()
    expect(page.get_by_role("alert")).to_have_text(re.compile(r"Password must be at least \d+ characters"))
    browser_errors[:] = [e for e in browser_errors if "status of 400" not in e]


@pytest.mark.parametrize("path", ["/", "/settings", "/connect/simplefin"])
def test_signed_out_pages_redirect_to_login(page: Page, live_server, path: str) -> None:
    page.goto(f"{live_server.url}{path}")
    expect(page).to_have_url(f"{live_server.url}/login")
    expect(page.get_by_role("heading", name="Welcome Back")).to_be_visible()


def test_pages_redirect_to_login_after_logout(page: Page, live_server, register) -> None:
    register()
    _sign_out(page, live_server.url)
    page.goto(f"{live_server.url}/settings")
    expect(page).to_have_url(f"{live_server.url}/login")
    # Going back shows no signed-in content either: the page is fetched again.
    page.goto(f"{live_server.url}/")
    expect(page).to_have_url(f"{live_server.url}/login")


def test_logout_signs_out_every_session(page: Page, new_context, live_server, register) -> None:
    username = register()

    other = new_context()
    try:
        other_page = other.new_page()
        _sign_in(other_page, live_server.url, username)
        expect(other_page).to_have_url(f"{live_server.url}/")

        _sign_out(page, live_server.url)

        other_page.goto(f"{live_server.url}/settings")
        expect(other_page).to_have_url(f"{live_server.url}/login")
    finally:
        other.close()


def test_action_on_a_page_signed_out_elsewhere_goes_to_login(page: Page, live_server, register, browser_errors) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    other_tab = page.context.new_page()
    _sign_out(other_tab, live_server.url)

    page.get_by_role("switch", name="Show pending transactions").click()

    expect(page).to_have_url(f"{live_server.url}/login")
    browser_errors[:] = [e for e in browser_errors if "status of 403" not in e]


def test_forged_csrf_token_is_refused(page: Page, live_server, register, browser_errors) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    page.locator('form[action="/logout"] input[name="csrf_token"]').evaluate("input => { input.value = 'forged'; }")
    page.get_by_role("button", name="Sign Out").click()
    expect(page.get_by_text("Invalid CSRF token")).to_be_visible()
    browser_errors[:] = [e for e in browser_errors if "status of 403" not in e]

    # The session survived the refused request, and the real token still works.
    page.goto(f"{live_server.url}/settings")
    expect(page.get_by_role("heading", name="Settings")).to_be_visible()
    page.get_by_role("button", name="Sign Out").click()
    expect(page).to_have_url(f"{live_server.url}/login")


def test_form_on_a_page_signed_out_elsewhere_goes_to_login(page: Page, live_server, register) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    other_tab = page.context.new_page()
    _sign_out(other_tab, live_server.url)

    page.get_by_role("button", name="Sign Out").click()

    expect(page).to_have_url(f"{live_server.url}/login")
