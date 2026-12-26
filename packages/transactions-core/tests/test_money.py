from decimal import Decimal

import pytest

from transactions_core import format_amount


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("1234.5", "CAD", "1,234.50"),
        ("-1234.567", "USD", "-1,234.57"),
        ("1234", "JPY", "1,234"),
        ("-1234.00", "KRW", "-1,234"),
        ("12.345", "KWD", "12.345"),
        ("-1234.5", "BHD", "-1,234.500"),
        ("1.23456", "CLF", "1.2346"),
        ("5", "https://bank.example/points", "5.00"),
        ("5", "", "5.00"),
        ("-12345678901234567890123456789012.345", "KWD", "-12,345,678,901,234,567,890,123,456,789,012.345"),
    ],
)
def test_amounts_have_the_decimals_of_their_currency(amount, currency, expected):
    assert format_amount(Decimal(amount), currency) == expected
