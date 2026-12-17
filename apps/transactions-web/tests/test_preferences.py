import re
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Self

import pytest

from transactions_web.routes import dashboard as dashboard_routes

HTMX = {"HX-Request": "true"}
NOW = datetime(2026, 10, 15, 16, 0, tzinfo=UTC)
"""Mid-month, so the transactions an hour or two earlier fall in the current month."""


@pytest.fixture(autouse=True)
def frozen_dashboard_clock(monkeypatch):
    """Pins the dashboard's "now" to ``NOW``, so the current month can't roll over mid-test."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(NOW.timestamp(), tz)

    monkeypatch.setattr(dashboard_routes, "datetime", FrozenDatetime)


@pytest.fixture
def connected(client, csrf, register, fake_provider, make_result, make_transaction):
    register()
    fake_provider.result = make_result(
        [
            make_transaction("SPEND", NOW - timedelta(hours=1), amount="-12.00", payee="Coffee Shop"),
            make_transaction("INCOME", NOW - timedelta(hours=2), amount="500.00", payee="Employer"),
            make_transaction("PENDING", None, amount="-3.00", payee="Gas Station"),
        ]
    )
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})


def _set(client, csrf, field: str, enabled: bool, headers=None):
    return client.post(
        f"/preferences/{field}", data={"enabled": str(enabled).lower(), "csrf_token": csrf()}, headers=headers
    )


def test_everything_is_shown_by_default(client, connected):
    page = client.get("/").text

    assert all(payee in page for payee in ("Coffee Shop", "Employer", "Gas Station"))


def test_hiding_money_in(client, csrf, connected):
    _set(client, csrf, "show_money_in", False)

    page = client.get("/").text
    assert "Employer" not in page
    assert "Coffee Shop" in page and "Gas Station" in page


def test_hiding_pending(client, csrf, connected):
    _set(client, csrf, "show_pending", False)

    page = client.get("/").text
    assert "Gas Station" not in page
    assert "Coffee Shop" in page and "Employer" in page


def _summary(client) -> str:
    match = re.search(r'<section id="month-summary".*?</section>', client.get("/").text, re.S)
    assert match
    return match.group(0)


def test_preferences_do_not_change_spending_totals(client, csrf, connected):
    before = _summary(client)
    assert "$12.00" in before

    _set(client, csrf, "show_money_in", False)
    _set(client, csrf, "show_pending", False)

    assert _summary(client) == before


def test_settings_lists_preferences(client, connected):
    page = client.get("/settings").text

    assert "Show money in" in page
    assert "Show pending transactions" in page


def test_htmx_change_returns_the_updated_card(client, csrf, connected):
    response = _set(client, csrf, "show_pending", False, headers=HTMX)

    assert "<html" not in response.text
    assert 'id="preferences"' in response.text
    assert 'aria-label="Show pending transactions"' in response.text
    assert response.text.count('aria-checked="false"') == 1


def test_change_without_htmx_redirects_to_settings(client, csrf, connected):
    response = client.post(
        "/preferences/show_pending", data={"enabled": "false", "csrf_token": csrf()}, follow_redirects=False
    )

    assert response.headers["location"] == "/settings"


def test_unknown_preference_is_not_found(client, csrf, connected):
    assert _set(client, csrf, "password_hash", False).status_code == 404


def test_preferences_are_per_user(client, csrf, connected, register):
    _set(client, csrf, "show_pending", False)

    register("bob")

    assert client.get("/settings").text.count('aria-checked="true"') == 2
