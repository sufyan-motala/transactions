"""The security headers as a real browser enforces them, not just as the server sends them."""

import uuid

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy.orm import Session

from transactions_web.auth import hash_password
from transactions_web.db import create_db_engine
from transactions_web.models import User

PASSWORD = "correct horse battery staple"

# Records every CSP violation on every page, from before any of the page's own scripts run.
RECORD_VIOLATIONS = """
window.__cspViolations = [];
document.addEventListener("securitypolicyviolation", (event) => {
  window.__cspViolations.push(`${event.violatedDirective} ${event.blockedURI}`);
});
"""


@pytest.fixture
def signed_in(page: Page, live_server) -> None:
    """Records CSP violations, then signs in a user created in the database.

    Not through ``register``: registrations are limited to 10 an hour per IP, for the whole suite.
    """
    page.add_init_script(RECORD_VIOLATIONS)
    username = f"csp-{uuid.uuid4().hex[:8]}"
    engine = create_db_engine(live_server.settings.database_url)
    try:
        with Session(engine) as session:
            session.add(User(username=username, password_hash=hash_password(PASSWORD)))
            session.commit()
    finally:
        engine.dispose()
    page.goto(f"{live_server.url}/login")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("link", name="Settings")).to_be_visible()


def _violations(page: Page) -> list[str]:
    return page.evaluate("window.__cspViolations")


def _take_csp_errors(browser_errors: list[str]) -> list[str]:
    """Removes the console errors a deliberate CSP violation causes; returns them."""
    csp = [error for error in browser_errors if "Content Security Policy" in error]
    others = [error for error in browser_errors if error not in csp]
    browser_errors[:] = others
    return csp


@pytest.mark.parametrize("path", ["/", "/settings", "/connect/simplefin"])
def test_pages_cause_no_csp_violations(page: Page, live_server, signed_in, path: str) -> None:
    response = page.goto(f"{live_server.url}{path}")
    assert response is not None and response.ok
    script_src = next(
        part.strip()
        for part in (response.header_value("content-security-policy") or "").split(";")
        if "script-src" in part
    )
    assert "'self'" in script_src and "unsafe" not in script_src
    page.wait_for_load_state("networkidle")
    # Tailwind (a CDN script that injects styles) and htmx both ran under the policy.
    assert page.evaluate("typeof window.tailwind") == "object"
    assert page.evaluate("typeof window.htmx") == "object"
    assert _violations(page) == []


def test_htmx_swap_causes_no_csp_violations(page: Page, live_server, signed_in) -> None:
    page.goto(f"{live_server.url}/settings")
    # The provider picker swaps the provider's form into the page.
    page.locator("#connect-panel a[href='/connect/simplefin']").click()
    expect(page.locator("#connect-panel").get_by_label("Setup Token")).to_be_visible()
    assert page.url == f"{live_server.url}/settings"
    page.wait_for_load_state("networkidle")
    assert _violations(page) == []


def test_csp_blocks_an_injected_inline_script(page: Page, live_server, signed_in, browser_errors) -> None:
    page.goto(live_server.url)
    ran = page.evaluate(
        """() => new Promise((resolve) => {
          const done = () => resolve(window.__injected === true);
          document.addEventListener("securitypolicyviolation", done, { once: true });
          const script = document.createElement("script");
          script.textContent = "window.__injected = true";
          document.body.appendChild(script);
        })"""
    )
    assert ran is False
    assert page.evaluate("window.__injected") is None
    assert [v.split()[0] for v in _violations(page)] == ["script-src-elem"]
    assert _take_csp_errors(browser_errors), "the browser did not report the blocked script"


def test_csp_blocks_an_inline_event_handler(page: Page, live_server, signed_in, browser_errors) -> None:
    page.goto(live_server.url)
    page.evaluate(
        """() => {
          const button = document.createElement("button");
          button.id = "injected";
          button.textContent = "injected";
          button.setAttribute("onclick", "window.__clicked = true");
          document.body.prepend(button);
        }"""
    )
    page.locator("#injected").click()
    page.wait_for_function("window.__cspViolations.length > 0")
    assert page.evaluate("window.__clicked") is None
    assert [v.split()[0] for v in _violations(page)] == ["script-src-attr"]
    assert _take_csp_errors(browser_errors)


def test_csp_blocks_scripts_from_other_sites(page: Page, live_server, signed_in, browser_errors) -> None:
    page.goto(live_server.url)
    outcome = page.evaluate(
        """() => new Promise((resolve) => {
          const script = document.createElement("script");
          script.src = "https://evil.example/x.js";
          script.onerror = () => resolve("blocked");
          script.onload = () => resolve("loaded");
          document.head.appendChild(script);
        })"""
    )
    assert outcome == "blocked"
    assert [v.split()[0] for v in _violations(page)] == ["script-src-elem"]
    assert _take_csp_errors(browser_errors)


def test_the_app_refuses_to_be_framed(page: Page, live_server, signed_in, browser_errors) -> None:
    """``frame-ancestors 'none'`` keeps the app out of frames, even on its own origin."""
    page.goto(f"{live_server.url}/settings")
    page.evaluate(
        """url => new Promise((resolve) => {
          const frame = document.createElement("iframe");
          frame.id = "framed";
          frame.onload = resolve;
          frame.src = url;
          document.body.appendChild(frame);
        })""",
        f"{live_server.url}/",
    )
    # Chromium replaces a refused frame with its error page.
    assert page.frames[1].url == "chrome-error://chromewebdata/"
    expect(page.frame_locator("#framed").locator("h1")).to_have_count(0)
    errors = _take_csp_errors(browser_errors)
    assert any("frame-ancestors 'none'" in error for error in errors)
