"""The dashboard's client-side behaviour: static/app.js and static/months.js in a real browser.

Users and data are written straight into the live server's database, so every test knows
exactly which months, rows and page boundaries it gets (demo mode's sample data is random).
"""

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import Page, expect
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.auth import hash_password
from transactions_web.db import create_db_engine
from transactions_web.models import Account, Connection, Link, Transaction, User
from transactions_web.queries import PAGE_SIZE

NOVEMBER = "November 2026"
OCTOBER = "October 2026"
NOVEMBER_ROWS = 30
OCTOBER_ROWS = 100
TOTAL_ROWS = NOVEMBER_ROWS + OCTOBER_ROWS
LOADER = "[hx-get^='/transactions?before=']"
LONG_NAME = "Very long merchant name " * 8 + "SupercalifragilisticexpialidociousUnbrokenWordWithoutAnySpacesAtAll"

assert TOTAL_ROWS > 2 * PAGE_SIZE, "the data must span at least three pages"


def _schedule() -> list[tuple[int, datetime]]:
    """``(number, occurred_at)`` of each seeded transaction, in insertion (and so id) order.

    Every three consecutive transactions share a timestamp, so ties fall across the page
    boundaries and the ``(occurred_at, id)`` cursor is exercised.
    """
    november = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)
    october = datetime(2026, 10, 30, 17, 0, tzinfo=UTC)
    schedule = []
    for start, count in ((november, NOVEMBER_ROWS), (october, OCTOBER_ROWS)):
        for i in range(count):
            schedule.append((len(schedule) + 1, start - timedelta(hours=4 * (i // 3))))
    return schedule


def _name(number: int) -> str:
    return LONG_NAME if number == 1 else f"Merchant {number:03d}"


# Newest first, and the most recently added first among transactions at the same moment.
EXPECTED_ORDER = [_name(n) for n, _ in sorted(_schedule(), key=lambda item: (item[1], item[0]), reverse=True)]


PASSWORD = "correct horse battery staple"


@dataclass
class Seeded:
    link_id: int


@contextmanager
def _session(live_server) -> Iterator[Session]:
    engine = create_db_engine(live_server.settings.database_url)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def sign_in(page: Page, live_server) -> str:
    """Creates a user in the database and signs in through the login form; returns the username."""
    username = f"js-{uuid.uuid4().hex[:8]}"
    with _session(live_server) as session:
        session.add(User(username=username, password_hash=hash_password(PASSWORD)))
        session.commit()
    page.goto(f"{live_server.url}/login")
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("link", name="Settings")).to_be_visible()
    return username


def _seed(live_server, username: str) -> Seeded:
    """One link with 30 transactions in November 2026 and 100 in October 2026 (see ``_schedule``)."""
    november = datetime(2026, 11, 28, 17, 0, tzinfo=UTC)
    with _session(live_server) as session:
        user_id = session.scalars(select(User.id).where(User.username == username)).one()
        link = Link(
            user_id=user_id,
            provider="demo",
            encrypted_credentials="unused: these tests never sync",
            last_sync_attempt_at=november,
            last_synced_at=november,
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
        for number, at in _schedule():
            session.add(
                Transaction(
                    account_id=account.id,
                    external_id=f"t{number:03d}",
                    amount=-Decimal(number) - Decimal("0.25"),
                    description=_name(number),
                    payee=None,
                    memo=None,
                    pending=False,
                    posted_at=at,
                    transacted_at=at,
                    occurred_at=at,
                )
            )
            # One at a time, so ids follow the schedule.
            session.flush()
        session.commit()
        return Seeded(link_id=link.id)


@pytest.fixture
def seeded(page: Page, live_server) -> Seeded:
    """A signed-in user with the seeded transactions, looking at the dashboard."""
    seeded = _seed(live_server, sign_in(page, live_server))
    page.goto(live_server.url)
    expect(page.locator("li[data-month-row]")).to_have_count(PAGE_SIZE)
    return seeded


def _rows(page: Page, month: str):
    return page.locator(f"li[data-month-row='{month}']")


def _toggle(page: Page, month: str):
    return page.locator(f"[data-month-toggle='{month}']")


def _load_everything(page: Page) -> None:
    """Scrolls the infinite-scroll loader into view, page by page, until every row is loaded."""
    rows = page.locator("li[data-month-row]")
    for loaded in range(2 * PAGE_SIZE, TOTAL_ROWS + PAGE_SIZE, PAGE_SIZE):
        # Scrolling once can miss: the loader may already be on screen when the previous page
        # lands, and an element that never leaves the viewport is never "revealed" again. So
        # keep nudging the current loader into view until the next page has arrived.
        page.wait_for_function(
            """([loader, rows, count]) => {
                if (document.querySelectorAll(rows).length >= count) return true;
                const element = document.querySelector(loader);
                if (element && !element.classList.contains("htmx-request")) {
                    window.scrollTo(0, 0);
                    element.scrollIntoView();
                }
                return false;
            }""",
            arg=[LOADER, "li[data-month-row]", min(loaded, TOTAL_ROWS)],
            polling=250,
        )
    # Not counted page by page: a loader that lands on screen (e.g. under a collapsed month)
    # fetches the next page by itself, so more than one page can arrive between polls.
    expect(rows).to_have_count(TOTAL_ROWS)
    expect(page.locator(LOADER)).to_have_count(0)


def _assert_all_hidden(page: Page, month: str) -> None:
    hidden = page.evaluate(
        "month => [...document.querySelectorAll(`li[data-month-row='${month}']`)]"
        ".every(li => getComputedStyle(li).display === 'none')",
        month,
    )
    assert hidden, f"some {month} rows are still shown"


# ---------- Infinite scroll ----------


def test_infinite_scroll_loads_every_page_once(page: Page, seeded: Seeded) -> None:
    _load_everything(page)

    names = page.locator("li[data-month-row] .text-sm.font-medium").all_inner_texts()
    assert len(names) == TOTAL_ROWS
    assert len(set(names)) == TOTAL_ROWS, "a transaction was shown twice"
    assert [name.strip() for name in names] == [name.strip() for name in EXPECTED_ORDER], "out of order"
    # October spans three pages, but its heading is shown once.
    expect(_toggle(page, OCTOBER)).to_have_count(1)
    expect(_toggle(page, NOVEMBER)).to_have_count(1)
    expect(_rows(page, NOVEMBER)).to_have_count(NOVEMBER_ROWS)
    expect(_rows(page, OCTOBER)).to_have_count(OCTOBER_ROWS)


# ---------- Collapsible months ----------


def test_collapsing_a_month_hides_its_rows_and_expanding_restores_them(page: Page, seeded: Seeded) -> None:
    toggle = _toggle(page, NOVEMBER)
    expect(toggle).to_have_attribute("aria-expanded", "true")

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    for row in _rows(page, NOVEMBER).all():
        expect(row).to_be_hidden()
    # Other months are untouched.
    expect(_rows(page, OCTOBER).first).to_be_visible()
    expect(_toggle(page, OCTOBER)).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("JSON.parse(localStorage.getItem('collapsed-months'))") == [NOVEMBER]

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    for row in _rows(page, NOVEMBER).all():
        expect(row).to_be_visible()
    assert page.evaluate("JSON.parse(localStorage.getItem('collapsed-months'))") == []


def test_collapsed_month_is_remembered_across_reloads(page: Page, seeded: Seeded) -> None:
    _toggle(page, NOVEMBER).click()
    expect(_toggle(page, NOVEMBER)).to_have_attribute("aria-expanded", "false")

    page.reload()
    expect(page.locator("li[data-month-row]")).to_have_count(PAGE_SIZE)
    expect(_toggle(page, NOVEMBER)).to_have_attribute("aria-expanded", "false")
    _assert_all_hidden(page, NOVEMBER)
    expect(_rows(page, OCTOBER).first).to_be_visible()

    _toggle(page, NOVEMBER).click()
    expect(_toggle(page, NOVEMBER)).to_have_attribute("aria-expanded", "true")
    expect(_rows(page, NOVEMBER).first).to_be_visible()


def test_rows_loaded_later_for_a_collapsed_month_stay_hidden(page: Page, seeded: Seeded) -> None:
    # October starts on the first page and continues over the next two.
    expect(_rows(page, OCTOBER)).to_have_count(PAGE_SIZE - NOVEMBER_ROWS)
    _toggle(page, OCTOBER).click()
    expect(_toggle(page, OCTOBER)).to_have_attribute("aria-expanded", "false")

    _load_everything(page)

    expect(_rows(page, OCTOBER)).to_have_count(OCTOBER_ROWS)
    _assert_all_hidden(page, OCTOBER)
    expect(_toggle(page, OCTOBER)).to_have_attribute("aria-expanded", "false")
    expect(_rows(page, NOVEMBER).first).to_be_visible()

    _toggle(page, OCTOBER).click()
    expect(_toggle(page, OCTOBER)).to_have_attribute("aria-expanded", "true")
    expect(_rows(page, OCTOBER).last).to_be_visible()
    expect(_rows(page, OCTOBER)).to_have_count(OCTOBER_ROWS)


def test_collapsing_months_brings_the_loader_into_view(page: Page, seeded: Seeded) -> None:
    """With every loaded month collapsed, the loader is on screen and fetches the next page unscrolled."""
    assert page.evaluate("window.scrollY") == 0
    _toggle(page, NOVEMBER).click()
    _toggle(page, OCTOBER).click()
    # Page two holds only October rows; collapsed, they bring page three in as well.
    expect(page.locator("li[data-month-row]")).to_have_count(TOTAL_ROWS)
    expect(page.locator(LOADER)).to_have_count(0)
    _assert_all_hidden(page, OCTOBER)
    _assert_all_hidden(page, NOVEMBER)


@pytest.mark.parametrize("failure", ["server error", "network error"])
def test_loader_retries_after_a_failed_page(
    page: Page, seeded: Seeded, browser_errors: list[str], failure: str
) -> None:
    """A failed next-page request must not leave the loader spinning for good: scrolling to it retries."""
    failed: list[str] = []

    def fail_once(route) -> None:
        if failed:
            route.continue_()
            return
        failed.append(route.request.url)
        if failure == "server error":
            route.fulfill(status=500, body="boom")
        else:
            route.abort()

    page.route("**/transactions?before=*", fail_once)
    event = "requestfinished" if failure == "server error" else "requestfailed"
    with page.expect_event(event, lambda request: "/transactions?before=" in request.url):
        page.locator(LOADER).scroll_into_view_if_needed()
    expect(page.locator(LOADER)).not_to_have_class(re.compile(r"\bhtmx-request\b"))
    rows = page.locator("li[data-month-row]")
    expect(rows).to_have_count(PAGE_SIZE)
    expect(page.locator("#toast-container > div")).to_have_count(0)  # It retries by itself.

    # Scroll away and back, as a user would.
    page.evaluate("window.scrollTo(0, 0)")
    expect(page.locator(LOADER)).not_to_be_in_viewport()
    page.locator(LOADER).scroll_into_view_if_needed()
    expect(rows).to_have_count(2 * PAGE_SIZE)
    assert len(failed) == 1
    # The failure itself is logged by the browser and htmx; that is expected here.
    assert browser_errors
    browser_errors.clear()


# ---------- Toasts ----------


def _show_error_toast(page: Page, live_server) -> None:
    """An invalid SimpleFIN token is refused before any network call and flashes an error toast."""
    page.goto(f"{live_server.url}/connect/simplefin")
    page.get_by_label("Setup Token").fill("not a setup token")
    page.get_by_role("button", name="Connect").click()
    expect(page.locator("#toast-container [role=alert]")).to_contain_text("The setup token is not valid")


def test_toast_dismisses_itself_after_five_seconds(page: Page, live_server) -> None:
    sign_in(page, live_server)
    page.clock.install()
    _show_error_toast(page, live_server)
    toast = page.locator("#toast-container > div")
    expect(toast).to_have_count(1)

    page.clock.run_for(4_000)
    expect(toast).to_be_visible()
    expect(toast).not_to_have_class("opacity-0")

    page.clock.run_for(1_500)
    expect(toast).to_have_count(0)


def test_toast_dismiss_button_removes_it(page: Page, live_server) -> None:
    sign_in(page, live_server)
    page.clock.install()
    _show_error_toast(page, live_server)
    page.locator("#toast-container").get_by_role("button", name="Dismiss").click()
    expect(page.locator("#toast-container > div")).to_have_count(0)


# ---------- data-confirm forms ----------


def test_confirm_form_is_cancelled_when_the_dialog_is_dismissed(page: Page, live_server, seeded: Seeded) -> None:
    page.goto(f"{live_server.url}/settings")
    messages: list[str] = []

    def dismiss(dialog) -> None:
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", dismiss)
    posts: list[str] = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
    page.get_by_role("button", name="Disconnect").click()

    assert messages == ["Disconnect and delete all of its data?"]
    expect(page.locator(".link-card")).to_have_count(1)
    page.reload()
    expect(page.locator(".link-card")).to_have_count(1)
    assert posts == []


def test_confirm_form_submits_when_the_dialog_is_accepted(page: Page, live_server, seeded: Seeded) -> None:
    page.goto(f"{live_server.url}/settings")
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(f"/links/{seeded.link_id}/delete")):
        page.get_by_role("button", name="Disconnect").click()
    expect(page.locator(".link-card")).to_have_count(0)
    with _session(live_server) as session:
        assert session.get(Link, seeded.link_id) is None


# ---------- Service worker ----------


def test_service_worker_registers_with_the_whole_site_in_scope(page: Page, live_server) -> None:
    sign_in(page, live_server)
    page.goto(live_server.url)
    scope = page.evaluate("navigator.serviceWorker.ready.then(registration => registration.scope)")
    assert scope == f"{live_server.url}/"
    script = page.evaluate("navigator.serviceWorker.ready.then(registration => registration.active.scriptURL)")
    assert script == f"{live_server.url}/sw.js"

    response = page.request.get(f"{live_server.url}/sw.js")
    assert response.ok
    assert "javascript" in response.headers["content-type"]
    assert "transactions-static" in response.text()


# ---------- Narrow screens ----------


@pytest.mark.parametrize("width", [320, 375])
def test_dashboard_has_no_horizontal_overflow_on_a_phone(page: Page, seeded: Seeded, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 740})
    page.reload()
    expect(page.locator("li[data-month-row]")).to_have_count(PAGE_SIZE)
    # A collapsed month and the sticky headings must not push anything sideways either.
    _toggle(page, NOVEMBER).click()
    expect(_toggle(page, NOVEMBER)).to_have_attribute("aria-expanded", "false")
    _load_everything(page)

    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"page is {overflow}px wider than a {width}px screen"
    wide = page.evaluate(
        """width => [...document.querySelectorAll('body *')]
        .filter(el => el.getBoundingClientRect().right > width + 0.5 && getComputedStyle(el).position !== 'fixed')
        .map(el => el.outerHTML.slice(0, 120))""",
        width,
    )
    assert wide == []
    # The long unbroken name is cut off rather than widening its row.
    page.evaluate("window.scrollTo(0, 0)")
    _toggle(page, NOVEMBER).click()
    long_row = page.locator("li[data-month-row]", has_text="Supercalifragilistic")
    expect(long_row).to_be_visible()
    box = long_row.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width


@pytest.mark.parametrize("width", [375, 1280])
def test_stuck_month_heading_is_not_covered_by_the_header(page: Page, seeded: Seeded, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 740})
    # Scroll well into October, so its heading is stuck at the top.
    page.locator("li[data-month-row]").nth(PAGE_SIZE - 5).scroll_into_view_if_needed()
    page.evaluate("window.scrollBy(0, 200)")
    header_bottom = page.evaluate("document.querySelector('header').getBoundingClientRect().bottom")
    heading = _toggle(page, OCTOBER)
    box = heading.bounding_box()
    assert box is not None
    assert box["y"] >= header_bottom - 0.5, f"heading top {box['y']}px is under the header (bottom {header_bottom}px)"
    heading.click(timeout=2_000)
    expect(heading).to_have_attribute("aria-expanded", "false")


# SimpleFIN names a custom currency by URL: one long word that can't wrap at spaces.
CUSTOM_CURRENCY = "https://www.example.com/rewards/flight-miles"


@pytest.mark.parametrize("path", ["/", "/settings"])
@pytest.mark.parametrize("width", [320, 375])
def test_custom_currency_url_causes_no_horizontal_overflow(
    page: Page, seeded: Seeded, live_server, width, path
) -> None:
    with _session(live_server) as session:
        account = session.scalars(select(Account).join(Connection).where(Connection.link_id == seeded.link_id)).one()
        account.currency = CUSTOM_CURRENCY
        # Spent this month, so the summary at the top names the currency too.
        transaction = session.scalars(select(Transaction).where(Transaction.account_id == account.id).limit(1)).one()
        now = datetime.now(UTC)
        transaction.posted_at = transaction.transacted_at = transaction.occurred_at = now
        session.commit()

    page.set_viewport_size({"width": width, "height": 740})
    page.goto(f"{live_server.url}{path}")
    expect(page.get_by_text(CUSTOM_CURRENCY).first).to_be_visible()

    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"{path} is {overflow}px wider than a {width}px screen"


@pytest.mark.parametrize("width", [320, 375])
def test_url_in_a_sync_problem_causes_no_horizontal_overflow(page: Page, seeded: Seeded, live_server, width) -> None:
    link_to_bank = "https://bank.example/reconnect/" + "a1b2c3d4" * 10
    with _session(live_server) as session:
        link = session.scalars(select(Link).where(Link.id == seeded.link_id)).one()
        link.last_sync_error = f"Sign in again at {link_to_bank}"
        link.sync_issues = [f"E2E Bank needs attention: {link_to_bank}"]
        session.commit()

    page.set_viewport_size({"width": width, "height": 740})
    page.goto(f"{live_server.url}/settings")
    expect(page.get_by_text(link_to_bank).first).to_be_visible()

    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"/settings is {overflow}px wider than a {width}px screen"


@pytest.mark.parametrize(("width", "left"), [(320, 24), (375, 24), (1280, 1280 - 24 - 384)])
def test_error_toast_fits_the_screen(page: Page, live_server, width: int, left: int) -> None:
    sign_in(page, live_server)
    page.clock.install()  # keeps the toast from dismissing itself while it is measured
    page.set_viewport_size({"width": width, "height": 740})
    _show_error_toast(page, live_server)

    box = page.locator("#toast-container [role=alert]").bounding_box()
    assert box is not None
    # The same 24px margin on both sides of a phone; at most 384px wide at the right of a larger screen.
    assert (box["x"], box["x"] + box["width"]) == pytest.approx((left, width - 24), abs=0.5)


@pytest.mark.parametrize("width", [320, 375, 1280])
def test_toast_with_a_long_url_keeps_dismiss_on_screen(page: Page, seeded: Seeded, live_server, width: int) -> None:
    link_to_bank = "https://bank.example/reconnect/" + "a1b2c3d4" * 10
    with _session(live_server) as session:
        link = session.scalars(select(Link).where(Link.id == seeded.link_id)).one()
        # The sync fails, as the seeded credentials can't be decrypted, and so reports this again.
        link.sync_issues = [f"E2E Bank needs attention: {link_to_bank}"]
        session.commit()

    page.set_viewport_size({"width": width, "height": 740})
    page.get_by_role("button", name="Sync now").click()

    toast = page.locator("#toast-container [role=alert]").filter(has_text=link_to_bank)
    dismiss = toast.get_by_role("button", name="Dismiss")
    expect(dismiss).to_be_in_viewport(ratio=1)
    dismiss.click()
    expect(toast).to_have_count(0)


# For each element: its number's line count and whether the number runs into the switch or date beside it.
AMOUNT_LAYOUT = """
(element) => {
  const texts = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const match = texts.currentNode.data.match(/-?[$]?[0-9][0-9,]*[.][0-9]+/);
    if (!match) continue;
    const range = document.createRange();
    range.setStart(texts.currentNode, match.index);
    range.setEnd(texts.currentNode, match.index + match[0].length);
    const lines = new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size;
    const beside = element.closest("li, .justify-between")?.querySelector("time, form");
    const overlaps = !!beside && range.getBoundingClientRect().right > beside.getBoundingClientRect().left;
    return { number: match[0], lines, overlaps };
  }
}
"""


@pytest.mark.parametrize(
    ("currency", "amount", "number"),
    [
        ("CAD", "-1234.50", "$1,234.50"),
        ("CAD", "-999999.99", "$999,999.99"),
        ("KWD", "-1234.500", "1,234.500"),
        ("KWD", "-999999.990", "999,999.990"),
        (CUSTOM_CURRENCY, "-999999.99", "999,999.99"),
    ],
)
def test_amounts_stay_on_one_line_on_a_small_phone(
    page: Page, seeded: Seeded, live_server, currency, amount, number
) -> None:
    with _session(live_server) as session:
        account = session.scalars(select(Account).join(Connection).where(Connection.link_id == seeded.link_id)).one()
        account.currency = currency
        account.balance = Decimal(amount)
        newest = select(Transaction).where(Transaction.account_id == account.id, Transaction.external_id == "t001")
        transaction = session.scalars(newest).one()
        transaction.amount = Decimal(amount)
        transaction.posted_at = transaction.transacted_at = transaction.occurred_at = datetime.now(UTC)
        session.commit()

    page.set_viewport_size({"width": 320, "height": 740})
    page.goto(live_server.url)
    summary = page.locator("#month-summary span", has_text=number).first
    heading = page.locator("[data-month-toggle] > span", has_text=number).first
    row = page.locator("[data-month-row] span", has_text=number).first
    for shown in (summary, heading, row):
        assert shown.evaluate(AMOUNT_LAYOUT) == {"number": number, "lines": 1, "overlaps": False}

    # Today's date may be narrow, so also try one of the widest.
    page.locator("[data-month-row] time").first.evaluate("(element) => { element.textContent = 'Mon, Mar 30' }")
    assert row.evaluate(AMOUNT_LAYOUT) == {"number": number, "lines": 1, "overlaps": False}

    page.goto(f"{live_server.url}/settings")
    balance = page.locator(".link-card .font-mono", has_text=number)
    assert balance.evaluate(AMOUNT_LAYOUT) == {"number": f"-{number}", "lines": 1, "overlaps": False}
