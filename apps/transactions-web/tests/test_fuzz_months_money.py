"""Seeded edge/fuzz tests for month grouping and money formatting."""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from transactions_web.months import month_bounds, month_label
from transactions_web.templating import format_money, format_totals

SEED = 20261215
ZONES = [
    "UTC", "America/Toronto", "America/St_Johns", "America/Los_Angeles", "Asia/Kolkata", "Asia/Kathmandu",
    "Asia/Tokyo", "Australia/Lord_Howe", "Australia/Sydney", "Pacific/Kiritimati", "Pacific/Pago_Pago",
    "Pacific/Apia", "Europe/London",
]  # fmt: skip


def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


@pytest.mark.parametrize("zone", ZONES)
def test_random_instants_fall_inside_their_own_month_bounds(zone):
    rng = random.Random(SEED)
    tz = _zone(zone)
    low, high = -2_208_988_800, 32_503_680_000 - 1  # the range the SimpleFIN parser accepts
    for _ in range(400):
        moment = datetime.fromtimestamp(rng.randint(low, high), UTC)
        start, end = month_bounds(moment, tz)
        assert start <= moment < end
        assert start.astimezone(tz).day == 1 and start.astimezone(tz).time() == datetime.min.time()
        assert end.astimezone(tz).day == 1
        assert month_label(start, tz) == month_label(moment, tz)
        assert month_label(end - timedelta(microseconds=1), tz) == month_label(moment, tz)
        assert month_label(end, tz) != month_label(moment, tz)


@pytest.mark.parametrize("zone", ZONES)
@pytest.mark.parametrize("year", [1970, 2000, 2024, 2100])
def test_consecutive_months_tile_without_gaps_across_dst(zone, year):
    tz = _zone(zone)
    moment = datetime(year, 1, 15, tzinfo=UTC)
    previous_end = None
    for _ in range(14):
        start, end = month_bounds(moment, tz)
        if previous_end is not None:
            assert start == previous_end
        assert end > start
        previous_end = end
        moment = end


@pytest.mark.parametrize(
    ("zone", "instant", "label"),
    [
        ("America/Toronto", datetime(2024, 3, 1, 4, 59, 59, tzinfo=UTC), "February 2024"),
        ("America/Toronto", datetime(2024, 3, 1, 5, 0, 0, tzinfo=UTC), "March 2024"),
        ("America/Toronto", datetime(2024, 11, 1, 3, 59, 59, tzinfo=UTC), "October 2024"),  # EDT still
        ("America/Toronto", datetime(2024, 12, 1, 4, 59, 59, tzinfo=UTC), "November 2024"),  # EST
        ("America/Toronto", datetime(2024, 12, 1, 5, 0, 0, tzinfo=UTC), "December 2024"),
        ("Pacific/Kiritimati", datetime(2023, 12, 31, 10, 0, 0, tzinfo=UTC), "January 2024"),  # UTC+14
        ("Pacific/Pago_Pago", datetime(2024, 1, 1, 10, 59, 59, tzinfo=UTC), "December 2023"),  # UTC-11
        ("Asia/Kathmandu", datetime(2024, 1, 31, 18, 15, 0, tzinfo=UTC), "February 2024"),  # UTC+5:45
        ("UTC", datetime(2024, 2, 29, 23, 59, 59, tzinfo=UTC), "February 2024"),  # leap day
        ("UTC", datetime(1970, 1, 1, tzinfo=UTC), "January 1970"),
        ("America/Toronto", datetime(1970, 1, 1, tzinfo=UTC), "December 1969"),
        ("UTC", datetime(2999, 12, 31, 23, 59, 59, tzinfo=UTC), "December 2999"),
    ],
)
def test_known_boundaries(zone, instant, label):
    assert month_label(instant, _zone(zone)) == label


@pytest.mark.parametrize("zone", ["America/Toronto", "Australia/Lord_Howe"])
def test_dst_month_lengths_are_not_24h_multiples(zone):
    tz = _zone(zone)
    lengths = set()
    for month in range(1, 13):
        start, end = month_bounds(datetime(2024, month, 10, tzinfo=UTC), tz)
        lengths.add(end - start)
    assert any((length % timedelta(days=1)) for length in lengths)


def test_naive_free_inputs_with_non_utc_offset_are_handled():
    plus14 = datetime(2024, 1, 1, 1, 0, tzinfo=UTC).astimezone(_zone("Pacific/Kiritimati"))
    start, end = month_bounds(plus14, _zone("UTC"))
    assert start == datetime(2024, 1, 1, tzinfo=UTC)
    assert end == datetime(2024, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("0", "USD", "$0.00"),
        ("-0", "USD", "$0.00"),
        ("-0.00", "CAD", "$0.00"),
        ("-0.004", "CAD", "-$0.00"),
        ("0.005", "USD", "$0.00"),  # half-even, as Decimal rounds
        ("0.015", "USD", "$0.02"),
        ("0.025", "USD", "$0.02"),
        ("-1234567.891", "EUR", "-€1,234,567.89"),
        ("1E+2", "GBP", "£100.00"),
        ("1E-10", "JPY", "¥0"),
        ("-1234", "JPY", "-¥1,234"),
        ("1234.00", "KRW", "1,234 KRW"),
        ("-12.345", "KWD", "-12.345 KWD"),
        ("5", "CHF", "5.00 CHF"),
        ("-5", "", "-5.00 "),
        ("1.10", "XYZ", "1.10 XYZ"),
        ("999999999999999999999999.99", "USD", "$999,999,999,999,999,999,999,999.99"),
        ("123456789012345678901234567890.57", "USD", "$123,456,789,012,345,678,901,234,567,890.57"),
        ("-123456789012345678901234567890.57", "USD", "-$123,456,789,012,345,678,901,234,567,890.57"),
    ],
)
def test_format_money_cases(amount, currency, expected):
    assert format_money(Decimal(amount), currency) == expected


def test_format_money_is_exact_beyond_default_context_precision():
    """`abs()` on a Decimal rounds to the context's 28 digits; a balance must not lose cents."""
    assert format_money(Decimal("-12345678901234567890123456789012.34"), "USD").endswith("789,012.34")


def test_random_amounts_match_exact_quantised_decimal():
    rng = random.Random(SEED)
    for _ in range(1000):
        digits = rng.randrange(1, 36)
        scale = rng.randrange(0, 8)
        sign = rng.choice(["", "-"])
        raw = str(rng.randrange(10**digits)).rjust(scale + 1, "0")
        text = f"{sign}{raw[: len(raw) - scale]}.{raw[len(raw) - scale :]}" if scale else f"{sign}{raw}"
        amount = Decimal(text)
        shown = format_money(amount, "USD")
        body = shown.removeprefix("-").removeprefix("$")
        expected = amount.copy_abs().quantize(Decimal("0.01"), rounding="ROUND_HALF_EVEN", context=_wide())
        assert Decimal(body.replace(",", "")) == expected
        assert shown.startswith("-") == (amount < 0)
        assert "." in body and len(body.split(".")[1]) == 2


def _wide():
    from decimal import Context

    return Context(prec=100)


def test_float_inputs_are_not_the_contract_but_decimals_never_pick_up_binary_noise():
    assert format_money(Decimal("0.1") + Decimal("0.2"), "USD") == "$0.30"


def test_totals_formatting():
    assert format_totals({}) == "0.00"
    assert format_totals({"CAD": Decimal("-0.001")}) == "-$0.00"
    assert (
        format_totals({"USD": Decimal("1"), "CAD": Decimal("2"), "CHF": Decimal("3")})
        == "$2.00 CAD · 3.00 CHF · $1.00 USD"
    )
