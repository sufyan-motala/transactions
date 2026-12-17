import re
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Self
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import Account, Connection, FetchResult, Transaction
from transactions_web.models import Account as AccountRow
from transactions_web.months import month_bounds, month_label
from transactions_web.routes import dashboard as dashboard_routes
from transactions_web.templating import format_totals

TORONTO = ZoneInfo("America/Toronto")  # The test settings' time zone.
NOW = datetime.now(UTC)
THIS_MONTH_START, _ = month_bounds(NOW, TORONTO)
LAST_MONTH = THIS_MONTH_START - timedelta(days=10)


@pytest.fixture(autouse=True)
def frozen_dashboard_clock(monkeypatch):
    """Pins the dashboard's "now" to ``NOW``, so the current month can't roll over mid-test."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(NOW.timestamp(), tz)

    monkeypatch.setattr(dashboard_routes, "datetime", FrozenDatetime)


def _account(account_id: str, currency: str) -> Account:
    return Account(
        id=account_id, connection_id="BANK", name=account_id, currency=currency, balance=Decimal(0), balance_date=NOW
    )


def _transaction(transaction_id: str, account_id: str, amount: str, when: datetime, pending=False) -> Transaction:
    return Transaction(
        id=transaction_id,
        connection_id="BANK",
        account_id=account_id,
        amount=Decimal(amount),
        description=transaction_id,
        posted_at=None if pending else when,
        transacted_at=when,
        pending=pending,
    )


def _result() -> FetchResult:
    return FetchResult(
        connections=[Connection(id="BANK", name="Big Bank")],
        accounts=[_account("Chequing", "CAD"), _account("Card", "USD")],
        transactions=[
            _transaction("Groceries", "Chequing", "-10.00", THIS_MONTH_START + timedelta(hours=1)),
            _transaction("Coffee", "Chequing", "-5.50", THIS_MONTH_START + timedelta(hours=2)),
            _transaction("Paycheque", "Chequing", "100.00", THIS_MONTH_START + timedelta(hours=3)),
            _transaction("Pending gas", "Chequing", "-3.00", THIS_MONTH_START + timedelta(hours=4), pending=True),
            _transaction("Book", "Card", "-7.00", THIS_MONTH_START + timedelta(hours=5)),
            _transaction("Rent", "Chequing", "-20.00", LAST_MONTH),
        ],
        issues=[],
    )


@pytest.fixture
def dashboard(client, csrf, register, fake_provider):
    """Returns a function rendering the dashboard after connecting the sample data."""
    register()
    fake_provider.result = _result()
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})
    return lambda: client.get("/").text


def _summary(page: str) -> str:
    match = re.search(r'<section id="month-summary".*?</section>', page, re.S)
    assert match
    return " ".join(match.group(0).split())


def _month_total(page: str, month: str) -> str:
    match = re.search(rf"data-month-name>{month}</span>\s*</span>\s*<span[^>]*>([^<]+) spent</span>", page)
    assert match, f"no total for {month}"
    return match.group(1)


def test_summary_shows_current_month_spending_per_currency(dashboard):
    summary = _summary(dashboard())

    assert month_label(NOW, TORONTO) in summary
    # Posted money out only: no paycheque, no pending; CAD and USD kept apart.
    assert "$15.50 CAD · $7.00 USD" in summary


def test_each_month_heading_shows_that_months_spending(dashboard):
    page = dashboard()

    assert _month_total(page, month_label(NOW, TORONTO)) == "$15.50 CAD · $7.00 USD"
    assert _month_total(page, month_label(LAST_MONTH, TORONTO)) == "$20.00"


def test_hidden_accounts_do_not_count(client, csrf, dashboard):
    with Session(client.app.state.engine) as session:
        card_id = session.scalars(select(AccountRow.id).where(AccountRow.name == "Card")).one()
    client.post(f"/accounts/{card_id}/visibility", data={"hidden": "true", "csrf_token": csrf()})

    assert "$15.50" in _summary(dashboard())
    assert "USD" not in _summary(dashboard())


def test_months_follow_the_configured_time_zone():
    # 23:30 on October 31 in Toronto is already November in UTC.
    late_october = datetime(2026, 11, 1, 3, 30, tzinfo=UTC)

    start, end = month_bounds(late_october, TORONTO)

    assert month_label(late_october, TORONTO) == "October 2026"
    assert (start, end) == (datetime(2026, 10, 1, 4, tzinfo=UTC), datetime(2026, 11, 1, 4, tzinfo=UTC))


def test_month_bounds_handle_year_end_and_daylight_saving():
    start, end = month_bounds(datetime(2026, 12, 15, tzinfo=UTC), TORONTO)

    # December starts in standard time (UTC-5) and ends at midnight on January 1.
    assert (start, end) == (datetime(2026, 12, 1, 5, tzinfo=UTC), datetime(2027, 1, 1, 5, tzinfo=UTC))


@pytest.mark.parametrize(
    ("totals", "expected"),
    [
        ({}, "0.00"),
        ({"CAD": Decimal("1234.5")}, "$1,234.50"),
        ({"USD": Decimal("7"), "CAD": Decimal("15.5")}, "$15.50 CAD · $7.00 USD"),
        ({"CAD": Decimal("1"), "CHF": Decimal("2")}, "$1.00 CAD · 2.00 CHF"),
    ],
)
def test_format_totals(totals, expected):
    assert format_totals(totals) == expected
