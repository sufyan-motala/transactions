"""Accessibility: axe-core scans of every page, plus keyboard-only checks.

axe-core comes bundled with ``axe-playwright-python``. It is injected with
``page.evaluate``, which runs through the DevTools protocol rather than as a page
script, so it works under the app's strict CSP (no inline scripts) without relaxing it.
The scans fail on serious or critical violations of the WCAG 2.0/2.1 A and AA rules,
at a desktop and a 375px-wide phone viewport.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Locator, Page, ViewportSize, expect
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.auth import hash_password
from transactions_web.db import create_db_engine
from transactions_web.models import Account, Connection, Link, Transaction, User

PASSWORD = "correct horse battery staple"
NOVEMBER = "November 2026"
OCTOBER = "October 2026"
WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]
FAILING_IMPACTS = {"serious", "critical"}
VIEWPORTS: dict[str, ViewportSize] = {
    "desktop": {"width": 1280, "height": 800},
    "phone": {"width": 375, "height": 812},
}

AXE = Axe()


@pytest.fixture(params=list(VIEWPORTS), ids=list(VIEWPORTS))
def viewport(request: pytest.FixtureRequest, page: Page) -> str:
    page.set_viewport_size(VIEWPORTS[request.param])
    return request.param


def _summarize(violations: list[dict[str, Any]]) -> str:
    lines = []
    for violation in violations:
        lines.append(f"[{violation['impact']}] {violation['id']}: {violation['help']} ({violation['helpUrl']})")
        for node in violation["nodes"][:5]:
            lines.append(f"    {' '.join(node['target'])}")
            summary = (node.get("failureSummary") or "").replace("\n", " ")
            lines.append(f"      {summary[:300]}")
        if len(violation["nodes"]) > 5:
            lines.append(f"    ... and {len(violation['nodes']) - 5} more")
    return "\n".join(lines)


def _without_dimmed_contrast(page: Page, violations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drops color-contrast findings inside ``.opacity-50``.

    Settings dims a hidden connection or account (and everything under a hidden one) to
    half opacity to show it is switched off; WCAG 1.4.3 exempts inactive components, and
    brightening them would undo that design. Every other rule still applies there.
    """
    kept = []
    for violation in violations:
        if violation["id"] == "color-contrast":
            nodes = [
                node
                for node in violation["nodes"]
                if not page.evaluate(
                    "selector => !!document.querySelector(selector)?.closest('.opacity-50')", node["target"][-1]
                )
            ]
            if not nodes:
                continue
            violation = {**violation, "nodes": nodes}
        kept.append(violation)
    return kept


def assert_accessible(page: Page, name: str) -> None:
    """Runs axe on the current page and fails on serious or critical WCAG A/AA violations."""
    page.wait_for_load_state("networkidle")
    # Contrast is measured on what is painted, so wait out hover states, htmx swaps and
    # finite CSS transitions (a swapped-in form fades in) rather than scanning mid-fade;
    # endless ones such as spinners never settle.
    page.mouse.move(0, 0)
    page.wait_for_function(
        "() => !document.querySelector('.htmx-request, .htmx-settling, .htmx-swapping, .htmx-added')"
        " && document.getAnimations().every(animation =>"
        "   animation.playState !== 'running' || animation.effect?.getTiming().iterations === Infinity)"
    )
    results = AXE.run(page, options={"runOnly": {"type": "tag", "values": WCAG_TAGS}, "resultTypes": ["violations"]})
    violations = _without_dimmed_contrast(page, results.response["violations"])
    if violations:
        print(f"\naxe violations on {name}:\n{_summarize(violations)}")
    failing = [v for v in violations if v["impact"] in FAILING_IMPACTS]
    assert not failing, f"serious/critical accessibility violations on {name}:\n{_summarize(failing)}"


# ---------- Data ----------


@contextmanager
def _session(live_server) -> Iterator[Session]:
    engine = create_db_engine(live_server.settings.database_url)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _sign_in(page: Page, live_server) -> str:
    username = f"a11y-{uuid.uuid4().hex[:8]}"
    with _session(live_server) as session:
        session.add(User(username=username, password_hash=hash_password(PASSWORD)))
        session.commit()
    page.goto(f"{live_server.url}/login")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("link", name="Settings", exact=True)).to_be_visible()
    return username


def _seed(live_server, username: str) -> None:
    """A link with one bank and account, a few transactions in two months, and a sync issue."""
    november = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)
    october = datetime(2026, 10, 28, 17, 0, tzinfo=UTC)
    with _session(live_server) as session:
        user_id = session.scalars(select(User.id).where(User.username == username)).one()
        link = Link(
            user_id=user_id,
            provider="demo",
            encrypted_credentials="unused: these tests never sync",
            last_sync_attempt_at=november,
            last_synced_at=november,
            sync_issues=["One account could not be updated."],
        )
        session.add(link)
        session.flush()
        connection = Connection(
            link_id=link.id, external_id="c1", name="E2E Bank", institution_id=None, institution_url=None
        )
        session.add(connection)
        session.flush()
        account = Account(
            connection_id=connection.id,
            external_id="a1",
            name="Chequing",
            currency="CAD",
            balance=Decimal("1000.00"),
            available_balance=None,
            balance_date=november,
        )
        session.add(account)
        session.flush()
        rows = [
            (november, Decimal("-12.50"), "Coffee Shop", True),
            (november - timedelta(days=1), Decimal("2500.00"), "Payroll", False),
            (november - timedelta(days=2), Decimal("-80.25"), "Groceries", False),
            (october, Decimal("-40.00"), "Gas Station", False),
            (october - timedelta(days=1), Decimal("-15.99"), "Streaming", False),
        ]
        for number, (at, amount, name, pending) in enumerate(rows):
            session.add(
                Transaction(
                    account_id=account.id,
                    external_id=f"t{number}",
                    amount=amount,
                    description=name,
                    payee=None,
                    memo=None,
                    pending=pending,
                    posted_at=None if pending else at,
                    transacted_at=at,
                    occurred_at=at,
                )
            )
        session.commit()


@pytest.fixture
def populated(page: Page, live_server) -> str:
    """A signed-in user with transactions in two months, looking at the dashboard."""
    _seed(live_server, _sign_in(page, live_server))
    page.goto(live_server.url)
    expect(_toggle(page, OCTOBER)).to_be_visible()
    return live_server.url


def _toggle(page: Page, month: str) -> Locator:
    return page.locator(f"[data-month-toggle='{month}']")


# ---------- axe scans ----------


def test_login_page(page: Page, live_server, viewport: str) -> None:
    page.goto(f"{live_server.url}/login")
    assert_accessible(page, f"login ({viewport})")


def test_login_page_with_error(page: Page, live_server, viewport: str, browser_errors: list[str]) -> None:
    page.goto(f"{live_server.url}/login")
    page.get_by_label("Username").fill("nobody")
    page.get_by_label("Password").fill("wrong password")
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("alert")).to_be_visible()
    # The rejected sign-in is a 400 response, which the browser logs as an error.
    browser_errors.clear()
    assert_accessible(page, f"login with error ({viewport})")


def test_register_page(page: Page, live_server, viewport: str) -> None:
    page.goto(f"{live_server.url}/register")
    assert_accessible(page, f"register ({viewport})")


def test_empty_dashboard(page: Page, live_server, register, viewport: str) -> None:
    register()
    page.goto(live_server.url)
    assert_accessible(page, f"empty dashboard ({viewport})")


def test_populated_dashboard_with_a_collapsed_month(page: Page, populated: str, viewport: str) -> None:
    assert_accessible(page, f"dashboard ({viewport})")
    _toggle(page, NOVEMBER).click()
    expect(_toggle(page, NOVEMBER)).to_have_attribute("aria-expanded", "false")
    assert_accessible(page, f"dashboard with {NOVEMBER} collapsed ({viewport})")


def test_settings_page(page: Page, populated: str, viewport: str) -> None:
    page.goto(f"{populated}/settings")
    expect(page.locator(".link-card")).to_have_count(1)
    assert_accessible(page, f"settings ({viewport})")


def test_settings_with_a_hidden_connection(page: Page, populated: str, viewport: str) -> None:
    page.goto(f"{populated}/settings")
    switch = page.get_by_role("switch", name="Show E2E Bank on the dashboard")
    switch.click()
    expect(page.get_by_role("switch", name="Show E2E Bank on the dashboard")).to_have_attribute("aria-checked", "false")
    assert_accessible(page, f"settings with a hidden connection ({viewport})")


def test_connect_picker_and_simplefin_form(page: Page, live_server, register, viewport: str) -> None:
    register()
    page.goto(f"{live_server.url}/settings")
    expect(page.get_by_text("Choose how to connect your bank:")).to_be_visible()
    assert_accessible(page, f"connect picker ({viewport})")

    page.get_by_role("link", name="SimpleFIN").click()
    expect(page.get_by_label("Setup Token")).to_be_visible()
    assert_accessible(page, f"SimpleFIN form in settings ({viewport})")

    page.goto(f"{live_server.url}/connect/simplefin")
    expect(page.get_by_label("Setup Token")).to_be_visible()
    assert_accessible(page, f"SimpleFIN connect page ({viewport})")


def test_demo_dashboard_and_settings(page: Page, demo_server, viewport: str) -> None:
    page.goto(demo_server.url)
    expect(page.locator("[data-month-toggle]").first).to_be_visible()
    assert_accessible(page, f"demo dashboard ({viewport})")

    page.goto(f"{demo_server.url}/settings")
    expect(page.locator(".link-card").first).to_be_visible()
    assert_accessible(page, f"demo settings ({viewport})")


# ---------- Keyboard ----------


def _tab_to(page: Page, target: Locator, limit: int = 40) -> None:
    """Presses Tab from the top of the page until ``target`` has focus."""
    page.locator("body").focus()
    for _ in range(limit):
        page.keyboard.press("Tab")
        if target.evaluate("element => element === document.activeElement"):
            return
    raise AssertionError(f"Tab never reached {target}")


def _assert_focus_visible(target: Locator) -> None:
    """The focused element draws a visible focus indicator (an outline or a ring)."""
    style = target.evaluate(
        "element => { const s = getComputedStyle(element);"
        " return {visible: element.matches(':focus-visible'), outline: s.outlineStyle,"
        " width: parseFloat(s.outlineWidth), shadow: s.boxShadow}; }"
    )
    assert style["visible"], "focus is not :focus-visible after keyboard navigation"
    has_outline = style["outline"] != "none" and style["width"] > 0
    assert has_outline or style["shadow"] != "none", f"no visible focus indicator: {style}"


def test_keyboard_reaches_sync_and_settings(page: Page, populated: str) -> None:
    sync = page.get_by_role("button", name="Sync now")
    _tab_to(page, sync)
    _assert_focus_visible(sync)
    page.keyboard.press("Tab")
    settings = page.get_by_role("link", name="Settings", exact=True)
    expect(settings).to_be_focused()
    _assert_focus_visible(settings)


@pytest.mark.parametrize("key", ["Enter", " "], ids=["enter", "space"])
def test_keyboard_toggles_months(page: Page, populated: str, key: str) -> None:
    toggle = _toggle(page, NOVEMBER)
    _tab_to(page, toggle)
    _assert_focus_visible(toggle)

    page.keyboard.press(key)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator(f"li[data-month-row='{NOVEMBER}']").first).to_be_hidden()
    expect(toggle).to_be_focused()

    page.keyboard.press(key)
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator(f"li[data-month-row='{NOVEMBER}']").first).to_be_visible()


@pytest.mark.parametrize("key", ["Enter", " "], ids=["enter", "space"])
def test_keyboard_operates_settings_switches(page: Page, populated: str, key: str) -> None:
    page.goto(f"{populated}/settings")
    name = "Show Chequing on the dashboard"
    switch = page.get_by_role("switch", name=name)
    expect(switch).to_have_attribute("aria-checked", "true")
    _tab_to(page, switch)
    _assert_focus_visible(switch)

    page.keyboard.press(key)
    # The link card is replaced, so look the switch up again.
    expect(page.get_by_role("switch", name=name)).to_have_attribute("aria-checked", "false")

    switch = page.get_by_role("switch", name=name)
    _tab_to(page, switch)
    page.keyboard.press(key)
    expect(page.get_by_role("switch", name=name)).to_have_attribute("aria-checked", "true")

    # Preference switches too.
    preference = page.locator("#preferences").get_by_role("switch").first
    before = preference.get_attribute("aria-checked")
    _tab_to(page, preference)
    _assert_focus_visible(preference)
    page.keyboard.press(key)
    expect(page.locator("#preferences").get_by_role("switch").first).not_to_have_attribute("aria-checked", before or "")
