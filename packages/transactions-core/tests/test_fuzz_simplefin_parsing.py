"""Seeded fuzz tests for SimpleFIN parsing: whatever the server sends, parsing never crashes or yields floats."""

import random
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from transactions_core import FetchResult
from transactions_core.errors import ProviderUnavailableError
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set

SEED = 20261215
ODD_VALUES: list[Any] = [
    None, True, False, 0, -1, 1.5, float("nan"), float("inf"), "", " ", "abc", "é☃😀", "\x00", [], {}, [None], {"a": 1},
    "1e5", 10**30, -(10**30),
]  # fmt: skip


def _account(**overrides: Any) -> dict[str, Any]:
    account = {
        "id": "A1",
        "conn_id": "C1",
        "name": "Chequing",
        "currency": "CAD",
        "balance": "10.00",
        "balance-date": 1_700_000_000,
        "transactions": [],
    }
    return {**account, **overrides}


def _transaction(**overrides: Any) -> dict[str, Any]:
    transaction = {"id": "T1", "posted": 1_700_000_000, "amount": "-1.00", "description": "Coffee"}
    return {**transaction, **overrides}


def _payload(accounts: list[Any], **extra: Any) -> dict[str, Any]:
    connection = {"conn_id": "C1", "name": "Bank", "org_id": "bank.example"}
    return {"connections": [connection], "accounts": accounts, **extra}


def _check_invariants(result: FetchResult) -> None:
    for account in result.accounts:
        assert isinstance(account.balance, Decimal) and account.balance.is_finite()
        assert account.balance_date.tzinfo is not None
    for transaction in result.transactions:
        assert isinstance(transaction.amount, Decimal) and transaction.amount.is_finite()
        for moment in (transaction.posted_at, transaction.transacted_at):
            assert moment is None or moment.utcoffset() == UTC.utcoffset(None)


@pytest.mark.parametrize("payload", [None, [], "x", 1, 1.5, True, [{}]])
def test_non_object_payload_is_rejected_cleanly(payload):
    with pytest.raises(ProviderUnavailableError):
        parse_account_set(payload)


@pytest.mark.parametrize("key", ["connections", "accounts", "errlist", "errors"])
@pytest.mark.parametrize("value", ODD_VALUES, ids=repr)
def test_odd_top_level_values_never_raise(key, value):
    payload = _payload([_account(transactions=[_transaction()])])
    payload[key] = value
    _check_invariants(parse_account_set(payload))


@pytest.mark.parametrize("field", ["id", "conn_id", "name", "currency", "balance", "balance-date", "transactions"])
@pytest.mark.parametrize("value", ODD_VALUES, ids=repr)
def test_odd_account_field_values_never_raise(field, value):
    result = parse_account_set(_payload([_account(**{field: value})]))
    _check_invariants(result)


@pytest.mark.parametrize("field", ["id", "posted", "amount", "description", "transacted_at", "pending", "extra"])
@pytest.mark.parametrize("value", ODD_VALUES, ids=repr)
def test_odd_transaction_field_values_never_raise(field, value):
    result = parse_account_set(_payload([_account(transactions=[_transaction(**{field: value})])]))
    _check_invariants(result)


@pytest.mark.parametrize("field", ["id", "conn_id", "name", "currency", "balance", "balance-date"])
def test_missing_account_field_skips_only_that_account(field):
    good = _account(id="GOOD")
    bad = _account(id="BAD")
    del bad[field]
    result = parse_account_set(_payload([bad, good]))
    assert [a.id for a in result.accounts] == ["GOOD"]
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize("field", ["id", "posted", "amount", "description"])
def test_missing_transaction_field_skips_only_that_transaction(field):
    bad = _transaction(id="BAD")
    del bad[field]
    result = parse_account_set(_payload([_account(transactions=[bad, _transaction(id="GOOD")])]))
    assert [t.id for t in result.transactions] == ["GOOD"]
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", "0"),
        ("-0", "-0"),
        ("-0.00", "-0.00"),
        ("1e2", "1E+2"),
        ("1E-2", "0.01"),
        ("-1.5e3", "-1.5E+3"),
        ("+12.50", "12.50"),
        ("  7.25  ", "7.25"),
        ("123456789012345678901234.99", "123456789012345678901234.99"),
        ("-0.0000000000000000001", "-1E-19"),
        ("١٢٣", "123"),  # Arabic-Indic digits are valid to Decimal
        (12, "12"),
        (1.25, "1.25"),
    ],
)
def test_amount_strings_parse_exactly_as_decimal(raw, expected):
    result = parse_account_set(_payload([_account(transactions=[_transaction(amount=raw)])]))
    assert [t.amount for t in result.transactions] == [Decimal(expected)]
    assert not result.issues


@pytest.mark.parametrize(
    "raw",
    [
        "NaN",
        "-nan",
        "sNaN",
        "Infinity",
        "-Inf",
        "1e999999999",
        "-1e999999999",
        "1e25",
        "9" * 40,
        "",
        "--1",
        "1,5",
        "1 2",
    ],
)
def test_unusable_amounts_skip_the_transaction(raw):
    result = parse_account_set(_payload([_account(transactions=[_transaction(amount=raw)])]))
    assert result.transactions == []
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


def test_huge_amount_in_account_balance_skips_the_account():
    result = parse_account_set(_payload([_account(balance="1e999999999")]))
    assert result.accounts == []
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize(
    "stamp", [10**18, -(10**18), 2**63, 253402300800, 253402300799, -62135596800, "9" * 30, 1e300, 32503680001]
)
def test_out_of_range_timestamps_are_skipped_not_raised(stamp):
    """Timestamps this far out would overflow local-time conversion when a page renders."""
    result = parse_account_set(_payload([_account(transactions=[_transaction(posted=stamp)])]))
    assert result.transactions == []
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (1, datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)),
        (-1, datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC)),
        ("1700000000", datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)),
        (1700000000.9, datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)),
        (32503679999, datetime(2999, 12, 31, 23, 59, 59, tzinfo=UTC)),
    ],
)
def test_edge_timestamps_parse_to_utc(stamp, expected):
    result = parse_account_set(_payload([_account(transactions=[_transaction(posted=stamp)])]))
    assert [t.posted_at for t in result.transactions] == [expected]


@pytest.mark.parametrize("org", ["bank", 5, None, [], ["sfin-url"]])
def test_non_object_v1_org_skips_only_that_account(org):
    legacy = _account(id="BAD", org=org)
    del legacy["conn_id"]
    good = _account(id="GOOD")
    result = parse_account_set({"accounts": [legacy, good], "connections": []})
    assert [a.id for a in result.accounts] == ["GOOD"]
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.parametrize("zero", [0, None, "", "0", 0.0, 0.5, -0.5, "00"])
def test_zero_posted_means_pending(zero):
    # Zero is checked after parsing: `"0"` or `0.5` used to post the transaction at 1970-01-01.
    result = parse_account_set(_payload([_account(transactions=[_transaction(posted=zero, transacted_at=zero)])]))
    [transaction] = result.transactions
    assert transaction.pending and transaction.posted_at is None and transaction.transacted_at is None
    assert result.issues == []


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("field", ["posted", "transacted_at"])
def test_boolean_transaction_timestamp_skips_only_that_transaction(field, flag):
    bad = _transaction(id="BAD", **{field: flag})
    result = parse_account_set(_payload([_account(transactions=[bad, _transaction(id="GOOD")])]))
    assert [t.id for t in result.transactions] == ["GOOD"]
    assert [(i.code, i.account_id) for i in result.issues] == [(INVALID_DATA_CODE, "A1")]


def test_boolean_balance_date_skips_the_account():
    # int(True) is 1, which used to date the balance to 1970-01-01.
    result = parse_account_set(_payload([_account(id="BAD", **{"balance-date": True}), _account(id="GOOD")]))
    assert [a.id for a in result.accounts] == ["GOOD"]
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


def test_unicode_text_survives_untouched():
    text = "Café ☕ 日本語 😀 \u202e RTL"
    result = parse_account_set(
        _payload([_account(name=text, transactions=[_transaction(description=text, payee=text, memo=text)])])
    )
    [account] = result.accounts
    [transaction] = result.transactions
    assert (account.name, transaction.description, transaction.payee, transaction.memo) == (text,) * 4


def _random_value(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(9 if depth < 2 else 7)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False])
    if kind == 2:
        return rng.randint(-(10**20), 10**20)
    if kind == 3:
        return rng.uniform(-1e30, 1e30)
    if kind == 4:
        return "".join(rng.choice("0123456789.eE+- NaIfy\u0661é") for _ in range(rng.randrange(12)))
    if kind == 5:
        return rng.choice(ODD_VALUES)
    if kind == 6:
        return str(rng.randint(-(10**9), 10**9))
    if kind == 7:
        return [_random_value(rng, depth + 1) for _ in range(rng.randrange(3))]
    return {rng.choice(["id", "name", "x"]): _random_value(rng, depth + 1) for _ in range(rng.randrange(3))}


def test_randomised_payloads_never_raise_or_return_floats():
    rng = random.Random(SEED)
    keys_account = ["id", "conn_id", "name", "currency", "balance", "available-balance", "balance-date", "extra", "org"]
    keys_tx = ["id", "posted", "amount", "description", "transacted_at", "pending", "payee", "memo", "extra"]
    for _ in range(500):
        transactions = []
        for _ in range(rng.randrange(4)):
            base = _transaction()
            transaction = {k: _random_value(rng) if rng.random() < 0.5 else base.get(k) for k in keys_tx}
            transactions.append({k: v for k, v in transaction.items() if v is not None or rng.random() < 0.5})
        base_account = _account()
        account = {k: _random_value(rng) if rng.random() < 0.4 else base_account.get(k) for k in keys_account}
        account = {k: v for k, v in account.items() if v is not None or rng.random() < 0.5}
        account["transactions"] = transactions
        payload = _payload([account, _random_value(rng)])
        if rng.random() < 0.3:
            payload["errlist"] = _random_value(rng)
        _check_invariants(parse_account_set(payload))
