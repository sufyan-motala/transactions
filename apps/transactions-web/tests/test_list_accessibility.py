"""The transaction list's accessibility structure (landmarks, headings, lists, time, screen-reader text)."""

import re
from datetime import UTC, datetime

import pytest

from transactions_web.queries import PAGE_SIZE


@pytest.fixture
def page(client, csrf, register, fake_provider, make_result, make_transaction) -> str:
    register()
    fake_provider.result = make_result(
        [
            make_transaction("T1", datetime(2026, 12, 10, 15, tzinfo=UTC), "-12.50", payee="Coffee"),
            make_transaction("T2", datetime(2026, 12, 9, 15, tzinfo=UTC), "40.00", payee="Refund"),
            make_transaction("T3", None, "-3.00", transacted_at=datetime(2026, 12, 8, 15, tzinfo=UTC), payee="Held"),
            make_transaction("T4", datetime(2026, 11, 20, 15, tzinfo=UTC), "-5.00", payee="Old"),
        ]
    )
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})
    return client.get("/").text


def test_months_are_headings_with_labelled_toggles_and_lists(page):
    assert "<h3" not in page
    assert len(re.findall(r"<h2\b", page)) == 2
    assert page.count('aria-expanded="true"') == 2
    assert 'aria-label="December 2026 transactions"' in page
    assert 'aria-label="November 2026 transactions"' in page
    assert page.count('<li data-month-row="December 2026"') == 3
    assert 'role="list"' in page


def test_dates_are_time_elements_with_machine_readable_datetime(page):
    assert re.findall(r'<time datetime="([\d-]+)"', page) == ["2026-12-10", "2026-12-09", "2026-12-08", "2026-11-20"]
    assert re.search(r"<time[^>]*>\s*Thu, Dec 10\s*</time>", page)


def test_amounts_state_direction_and_pending_for_screen_readers(page):
    assert '<span class="sr-only">Spent </span>' in page
    assert '<span class="sr-only">Received </span>' in page
    assert page.count('<span class="sr-only">Received </span>') == 1
    assert 'Pending<span class="sr-only"> transaction</span>' in page


def test_decorative_icons_are_hidden_and_long_text_is_contained(page):
    assert 'shrink-0 border border-white/5" aria-hidden="true"' in page
    assert 'title="Chequing · Big Bank"' in page
    assert "line-clamp" not in page and "break-all" not in page
    assert "truncate" in page


def test_muted_text_meets_contrast_and_focus_and_tap_targets(page):
    assert "text-gray-500" not in page and "text-gray-600 self-start" not in page
    assert "min-h-[44px]" in page
    assert "focus-visible:outline" in page


def test_header_controls_have_names_and_big_targets(page):
    assert 'aria-label="Sync now"' in page
    assert 'aria-label="Settings"' in page
    assert page.count("min-w-[44px] min-h-[44px]") == 2
    assert 'id="sync-status" role="status"' in page
    assert 'aria-labelledby="month-summary-month"' in page


def test_more_partial_keeps_structure_and_announces_loading(
    client, csrf, register, fake_provider, make_result, make_transaction
):
    register()
    fake_provider.result = make_result(
        [
            make_transaction(f"T{i}", datetime(2026, 12, 10, 15, tzinfo=UTC).replace(minute=i % 60, second=i // 60))
            for i in range(PAGE_SIZE + 5)
        ]
    )
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})
    first = client.get("/").text
    assert 'role="status"' in first and "Loading more transactions" in first
    url = re.search(r'hx-get="(/transactions\?[^"]+)"', first)
    assert url
    second = client.get(url.group(1).replace("&amp;", "&")).text
    assert "<h2" not in second
    assert second.count("<li data-month-row=") == 5
    assert second.count("<time datetime=") == 5
    assert 'aria-label="December 2026 transactions"' in second
    assert "Loading more transactions" not in second


def test_time_element_uses_local_day_across_utc_boundary(
    client, csrf, register, fake_provider, make_result, make_transaction
):
    """02:00Z on Dec 1 is still Nov 30 in the test timezone (America/Toronto)."""
    register()
    fake_provider.result = make_result(
        [make_transaction("TZ", datetime(2026, 12, 1, 2, tzinfo=UTC), "-1.00", payee="Late")]
    )
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})
    page = client.get("/").text
    assert re.findall(r'<time datetime="([\d-]+)"', page) == ["2026-11-30"]
    assert '<li data-month-row="November 2026"' in page
    assert 'data-month-row="December 2026"' not in page
