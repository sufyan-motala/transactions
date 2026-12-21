"""Lone UTF-16 surrogates in SimpleFIN strings.

A JSON escape such as ``"\\ud83c"`` (a truncated emoji) decodes to a lone surrogate, which
SQLite cannot encode. Display text has them replaced by U+FFFD; identifiers holding one are
unusable, so their record is skipped and reported like any other malformed record.
"""

import copy
import dataclasses
import json
from collections.abc import Iterator
from typing import Any

import pytest

from transactions_core import FetchIssue
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set

LONE_HIGH = json.loads('"\\ud83c"')
LONE_LOW = json.loads('"\\udf55"')
PIZZA = "\U0001f355"
REPLACEMENT = "\ufffd"


def _strings(value: Any) -> Iterator[str]:
    """Every string anywhere in a parse result: dataclass fields, mapping keys and values, list items."""
    if isinstance(value, str):
        yield value
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            yield from _strings(getattr(value, field.name))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


def _assert_utf8_encodable(result) -> None:
    for text in _strings(result):
        text.encode("utf-8")  # Raises UnicodeEncodeError on a lone surrogate.


def _invalid(result) -> list[FetchIssue]:
    return [issue for issue in result.issues if issue.code == INVALID_DATA_CODE]


def _second_account(v2_account_set, **overrides) -> dict:
    account = copy.deepcopy(v2_account_set["accounts"][0])
    account.update({"id": "ACT-2", "name": "Savings"}, **overrides)
    for index, transaction in enumerate(account["transactions"]):
        transaction["id"] = f"TXN-2-{index}"
    return account


def test_fixture_values_really_are_lone_surrogates():
    for value in (LONE_HIGH, LONE_LOW):
        assert len(value) == 1
        with pytest.raises(UnicodeEncodeError):
            value.encode("utf-8")


# Display text


def test_truncated_emoji_in_description_is_replaced_and_the_transaction_kept(v2_account_set):
    v2_account_set["accounts"][0]["transactions"][0]["description"] = json.loads('"Pizza \\ud83c"')

    result = parse_account_set(v2_account_set)

    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    assert result.transactions[0].description == "Pizza " + REPLACEMENT
    assert _invalid(result) == []
    _assert_utf8_encodable(result)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"a{LONE_HIGH}b", f"a{REPLACEMENT}b"),
        (f"{LONE_LOW}", REPLACEMENT),
        (f"{LONE_HIGH}{LONE_HIGH}", REPLACEMENT * 2),
        # A low surrogate before a high one is not a pair: both are lone.
        (f"{LONE_LOW}{LONE_HIGH}", REPLACEMENT * 2),
        (f"x{PIZZA}{LONE_HIGH}", f"x{PIZZA}{REPLACEMENT}"),
    ],
)
def test_each_lone_surrogate_becomes_one_replacement_character(v2_account_set, raw, expected):
    v2_account_set["accounts"][0]["transactions"][0]["description"] = raw

    assert parse_account_set(v2_account_set).transactions[0].description == expected


@pytest.mark.parametrize(
    "text",
    [
        f"Pizza {PIZZA}",
        json.loads('"Pizza \\ud83c\\udf55"'),  # A valid surrogate pair, as json.loads produces it.
        "Café — 東京 ✓",
    ],
)
def test_valid_text_is_preserved_unchanged(v2_account_set, text):
    transaction = v2_account_set["accounts"][0]["transactions"][0]
    transaction.update(description=text, payee=text, memo=text)
    v2_account_set["accounts"][0]["name"] = text

    result = parse_account_set(v2_account_set)

    parsed = result.transactions[0]
    assert (parsed.description, parsed.payee, parsed.memo) == (text, text, text)
    assert result.accounts[0].name == text
    assert _invalid(result) == []


def test_json_surrogate_pair_round_trips_as_the_real_emoji(v2_account_set):
    v2_account_set["accounts"][0]["transactions"][0]["description"] = json.loads('"\\ud83c\\udf55"')

    assert parse_account_set(v2_account_set).transactions[0].description == PIZZA


def test_v2_display_fields_are_all_cleaned(v2_account_set):
    connection = v2_account_set["connections"][0]
    account = v2_account_set["accounts"][0]
    transaction = account["transactions"][0]
    connection["name"] = f"Big Bank {LONE_HIGH}"
    account["name"] = f"Chequing {LONE_LOW}"
    account["currency"] = f"CA{LONE_HIGH}"
    transaction["description"] = f"Pizza {LONE_HIGH}"
    transaction["payee"] = f"Pizza Place {LONE_HIGH}"
    transaction["memo"] = f"{LONE_LOW} memo"

    result = parse_account_set(v2_account_set)

    assert result.connections[0].name == f"Big Bank {REPLACEMENT}"
    assert result.connections[0].id == "CON-1"
    assert result.accounts[0].name == f"Chequing {REPLACEMENT}"
    assert result.accounts[0].currency == f"CA{REPLACEMENT}"
    parsed = result.transactions[0]
    assert parsed.id == "TXN-1"
    assert parsed.description == f"Pizza {REPLACEMENT}"
    assert parsed.payee == f"Pizza Place {REPLACEMENT}"
    assert parsed.memo == f"{REPLACEMENT} memo"
    assert _invalid(result) == []
    _assert_utf8_encodable(result)


def test_errlist_code_and_message_are_cleaned(v2_account_set):
    v2_account_set["errlist"] = [{"code": f"con.{LONE_HIGH}", "msg": f"Reauthenticate {LONE_LOW}", "conn_id": "CON-1"}]

    result = parse_account_set(v2_account_set)

    assert result.issues == [
        FetchIssue(code=f"con.{REPLACEMENT}", message=f"Reauthenticate {REPLACEMENT}", connection_id="CON-1")
    ]


def test_v1_error_strings_are_cleaned(v1_account_set):
    v1_account_set["errors"] = [f"Old Bank {LONE_HIGH} needs attention"]

    result = parse_account_set(v1_account_set)

    assert [issue.message for issue in result.issues] == [f"Old Bank {REPLACEMENT} needs attention"]
    _assert_utf8_encodable(result)


def test_v1_organization_and_account_display_text_is_cleaned(v1_account_set):
    account = v1_account_set["accounts"][0]
    account["org"]["name"] = f"Old Bank {LONE_HIGH}"
    account["name"] = f"Savings {LONE_LOW}"
    account["transactions"][0]["description"] = f"Interest {LONE_HIGH}"

    result = parse_account_set(v1_account_set)

    assert result.connections[0].name == f"Old Bank {REPLACEMENT}"
    assert result.connections[0].id == "oldbank.example"
    assert result.accounts[0].name == f"Savings {REPLACEMENT}"
    assert result.transactions[0].description == f"Interest {REPLACEMENT}"
    _assert_utf8_encodable(result)


@pytest.mark.parametrize("level", ["account", "transaction"])
def test_extra_keys_and_values_are_cleaned_at_any_depth(v2_account_set, level):
    account = v2_account_set["accounts"][0]
    target = account if level == "account" else account["transactions"][0]
    target["extra"] = {
        f"key{LONE_HIGH}": f"value{LONE_LOW}",
        "nested": {f"inner{LONE_LOW}": [f"a{LONE_HIGH}", {"deep": [f"{LONE_HIGH}"]}, 3, None, True]},
        "list": [f"x{LONE_HIGH}", PIZZA, 1.5],
        "kept": f"ok {PIZZA}",
        "number": 42,
    }

    result = parse_account_set(v2_account_set)

    parsed = result.accounts[0] if level == "account" else result.transactions[0]
    assert parsed.extra == {
        f"key{REPLACEMENT}": f"value{REPLACEMENT}",
        "nested": {f"inner{REPLACEMENT}": [f"a{REPLACEMENT}", {"deep": [REPLACEMENT]}, 3, None, True]},
        "list": [f"x{REPLACEMENT}", PIZZA, 1.5],
        "kept": f"ok {PIZZA}",
        "number": 42,
    }
    assert _invalid(result) == []
    _assert_utf8_encodable(result)


# Identifiers


def test_transaction_with_surrogate_id_is_skipped_and_scoped_to_its_account(v2_account_set):
    v2_account_set["accounts"][0]["transactions"][0]["id"] = f"TXN-{LONE_HIGH}"

    result = parse_account_set(v2_account_set)

    assert [t.id for t in result.transactions] == ["TXN-2"]
    assert [(i.connection_id, i.account_id) for i in _invalid(result)] == [("CON-1", "ACT-1")]
    _assert_utf8_encodable(result)


def test_account_with_surrogate_id_is_skipped_without_naming_the_bad_id(v2_account_set):
    v2_account_set["accounts"].append(_second_account(v2_account_set, id=f"ACT-{LONE_HIGH}"))

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    [issue] = _invalid(result)
    assert issue.account_id is None
    assert issue.connection_id in (None, "CON-1")
    _assert_utf8_encodable(result)


def test_account_with_surrogate_conn_id_is_skipped_without_naming_the_bad_id(v2_account_set):
    v2_account_set["accounts"].append(_second_account(v2_account_set, conn_id=f"CON-{LONE_LOW}"))

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    [issue] = _invalid(result)
    assert issue.connection_id is None
    assert issue.account_id in (None, "ACT-2")
    _assert_utf8_encodable(result)


def test_connection_with_surrogate_conn_id_is_skipped_and_unscoped(v2_account_set):
    v2_account_set["connections"].append({"conn_id": f"CON-{LONE_HIGH}", "name": "Other", "org_id": "ORG-2"})

    result = parse_account_set(v2_account_set)

    assert [connection.id for connection in result.connections] == ["CON-1"]
    assert [(i.connection_id, i.account_id) for i in _invalid(result)] == [(None, None)]
    _assert_utf8_encodable(result)


def test_connection_with_surrogate_org_id_is_skipped_and_scoped_to_its_conn_id(v2_account_set):
    v2_account_set["connections"].append({"conn_id": "CON-2", "name": "Other", "org_id": f"ORG-{LONE_HIGH}"})

    result = parse_account_set(v2_account_set)

    assert [connection.id for connection in result.connections] == ["CON-1"]
    assert [(i.connection_id, i.account_id) for i in _invalid(result)] == [("CON-2", None)]
    _assert_utf8_encodable(result)


@pytest.mark.parametrize(
    "org",
    [
        {"id": f"ORG-{LONE_HIGH}", "domain": "oldbank.example", "sfin-url": "https://sfin.example", "name": "Old"},
        {"domain": f"oldbank{LONE_LOW}.example", "sfin-url": "https://sfin.example", "name": "Old"},
        {"sfin-url": f"https://sfin{LONE_HIGH}.example"},
    ],
    ids=["org-id", "domain", "sfin-url"],
)
def test_v1_account_with_surrogate_organization_identity_is_skipped(v1_account_set, org):
    good = copy.deepcopy(v1_account_set["accounts"][0])
    bad = copy.deepcopy(good)
    bad.update(id="ACT-10", org=org)
    bad["transactions"][0]["id"] = "TXN-10"
    v1_account_set["accounts"].append(bad)

    result = parse_account_set(v1_account_set)

    assert [account.id for account in result.accounts] == ["ACT-9"]
    assert [connection.id for connection in result.connections] == ["oldbank.example"]
    assert [t.id for t in result.transactions] == ["TXN-9"]
    [issue] = _invalid(result)
    assert issue.connection_id is None
    _assert_utf8_encodable(result)


def test_v1_transaction_with_surrogate_id_is_skipped_and_scoped(v1_account_set):
    v1_account_set["accounts"][0]["transactions"].append(
        {"id": f"TXN-{LONE_HIGH}", "posted": 1767139200, "amount": "1.00", "description": "Bad"}
    )

    result = parse_account_set(v1_account_set)

    assert [t.id for t in result.transactions] == ["TXN-9"]
    assert [(i.connection_id, i.account_id) for i in _invalid(result)] == [("oldbank.example", "ACT-9")]


def test_other_records_still_parse_alongside_skipped_ones(v2_account_set):
    v2_account_set["accounts"].append(_second_account(v2_account_set, id=f"ACT-{LONE_HIGH}"))
    v2_account_set["accounts"][0]["transactions"].append(
        {"id": f"T-{LONE_LOW}", "posted": 1767139200, "amount": "1.00", "description": "x"}
    )
    v2_account_set["accounts"][0]["transactions"][0]["description"] = f"Pizza {LONE_HIGH}"

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    assert result.transactions[0].description == f"Pizza {REPLACEMENT}"
    assert len(_invalid(result)) == 2
    _assert_utf8_encodable(result)


# Provider-reported error scopes


@pytest.mark.parametrize("key", ["conn_id", "account_id"])
def test_errlist_ids_with_surrogates_do_not_leak_into_the_issue(v2_account_set, key):
    v2_account_set["errlist"] = [{"code": "act.missingdata", "msg": "Incomplete", key: f"ID-{LONE_HIGH}"}]

    result = parse_account_set(v2_account_set)

    assert result.issues == [FetchIssue(code="act.missingdata", message="Incomplete")]


def test_errlist_keeps_its_good_id_when_the_other_is_bad(v2_account_set):
    v2_account_set["errlist"] = [
        {"code": "act.missingdata", "msg": "Incomplete", "conn_id": "CON-1", "account_id": f"ACT-{LONE_LOW}"}
    ]

    result = parse_account_set(v2_account_set)

    assert result.issues == [FetchIssue(code="act.missingdata", message="Incomplete", connection_id="CON-1")]


@pytest.mark.parametrize(("value", "expected"), [(12, "12"), (12.0, "12.0"), (0, None), ("", None)])
def test_errlist_ids_without_surrogates_keep_their_scope(v2_account_set, value, expected):
    v2_account_set["errlist"] = [{"code": "act.missingdata", "msg": "Incomplete", "account_id": value}]

    result = parse_account_set(v2_account_set)

    assert result.issues == [FetchIssue(code="act.missingdata", message="Incomplete", account_id=expected)]
