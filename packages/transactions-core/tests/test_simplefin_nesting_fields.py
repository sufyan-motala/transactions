"""Deep nesting in fields that should be plain text, where ``str()`` of the value exhausts the stack."""

from typing import Any

import pytest

from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set


class TooDeep:
    """Stands in for a deeply nested list: the depth ``str()`` survives varies by machine."""

    def __str__(self) -> str:
        raise RecursionError


def account_set() -> dict[str, Any]:
    transactions = [
        {"id": id_, "posted": 1700000000, "amount": "-1.00", "description": "Coffee"} for id_ in ("first", "second")
    ]
    account = {"id": "a", "conn_id": "c", "name": "Chequing", "currency": "CAD", "balance": "1.00"}
    return {
        "errlist": [],
        "connections": [{"conn_id": "c", "name": "Bank", "org_id": "o"}],
        "accounts": [{**account, "balance-date": 1700000000, "transactions": transactions}],
    }


@pytest.mark.parametrize("field", ["id", "amount", "description", "payee", "memo"])
def test_nested_transaction_field_skips_only_that_transaction(field: str) -> None:
    payload = account_set()
    payload["accounts"][0]["transactions"][0][field] = TooDeep()

    result = parse_account_set(payload)

    assert [transaction.id for transaction in result.transactions] == ["second"]
    assert [(issue.code, issue.account_id) for issue in result.issues] == [(INVALID_DATA_CODE, "a")]


@pytest.mark.parametrize("field", ["code", "msg", "conn_id", "account_id"])
def test_nested_error_field_keeps_the_accounts_and_reports_an_issue(field: str) -> None:
    payload = {**account_set(), "errlist": [{"code": "gen.", "msg": "Down"} | {field: TooDeep()}]}

    result = parse_account_set(payload)

    assert len(result.transactions) == 2
    assert [(i.code, i.connection_id, i.account_id) for i in result.issues] == [(INVALID_DATA_CODE, None, None)]


def test_nested_v1_error_keeps_the_other_errors() -> None:
    payload = {**account_set(), "errors": [TooDeep(), "Down"]}
    del payload["errlist"]

    result = parse_account_set(payload)

    assert len(result.accounts) == 1
    assert [(i.code, i.message) for i in result.issues[1:]] == [("gen.", "Down")]
    assert result.issues[0].code == INVALID_DATA_CODE


@pytest.mark.parametrize("field", ["name", "id", "balance"])
def test_nested_account_field_skips_the_account(field: str) -> None:
    payload = account_set()
    payload["accounts"].append({**payload["accounts"][0], "id": "b", field: TooDeep()})

    result = parse_account_set(payload)

    assert [account.id for account in result.accounts] == ["a"]
    assert [issue.code for issue in result.issues] == [INVALID_DATA_CODE]
