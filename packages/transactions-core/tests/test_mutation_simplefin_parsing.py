"""Pins exact parsing boundaries that mutation testing showed were untested.

Each test kills a mutant that the rest of the suite let through: off-by-one range
limits and the strict boolean check on ``pending``.
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set

FIRST_SECOND_OF_1900 = -2208988800
FIRST_SECOND_OF_3000 = 32503680000


def _account_set(**transaction) -> dict:
    return {
        "errlist": [],
        "connections": [{"conn_id": "CON-1", "name": "Bank", "org_id": "ORG-1"}],
        "accounts": [
            {
                "id": "ACT-1",
                "conn_id": "CON-1",
                "name": "Chequing",
                "currency": "CAD",
                "balance": "0",
                "balance-date": 1767225600,
                "transactions": [
                    {"id": "TXN-1", "posted": 1767139200, "amount": "-1", "description": "x", **transaction}
                ],
            }
        ],
    }


@pytest.mark.parametrize(
    ("posted", "expected"),
    [
        (FIRST_SECOND_OF_1900, datetime(1900, 1, 1, tzinfo=UTC)),
        (FIRST_SECOND_OF_3000, datetime(3000, 1, 1, tzinfo=UTC)),
    ],
)
def test_timestamps_at_the_limits_are_accepted(posted, expected):
    result = parse_account_set(_account_set(posted=posted))

    assert result.issues == []
    assert result.transactions[0].posted_at == expected


@pytest.mark.parametrize("posted", [FIRST_SECOND_OF_1900 - 1, FIRST_SECOND_OF_3000 + 1])
def test_timestamps_just_past_the_limits_are_skipped(posted):
    result = parse_account_set(_account_set(posted=posted))

    assert result.transactions == []
    assert [issue.code for issue in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize("amount", ["9.999999999999999999999999e24", "1e24", "-9e24"])
def test_amounts_just_under_1e25_are_accepted(amount):
    result = parse_account_set(_account_set(amount=amount))

    assert result.issues == []
    assert result.transactions[0].amount == Decimal(amount)


@pytest.mark.parametrize("amount", ["1e25", "-1e25", "10000000000000000000000000"])
def test_amounts_of_1e25_or_more_are_skipped(amount):
    result = parse_account_set(_account_set(amount=amount))

    assert result.transactions == []
    assert [issue.code for issue in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize("pending", [1, "true", "1"])
def test_only_a_json_true_marks_a_posted_transaction_pending(pending):
    """The protocol's ``pending`` is a boolean; a truthy non-boolean on a posted transaction is not pending."""
    [transaction] = parse_account_set(_account_set(pending=pending)).transactions

    assert transaction.pending is False


def test_json_true_marks_a_posted_transaction_pending():
    [transaction] = parse_account_set(_account_set(pending=True)).transactions

    assert transaction.pending is True
    assert transaction.posted_at is not None
