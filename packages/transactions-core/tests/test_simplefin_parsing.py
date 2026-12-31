from datetime import UTC, datetime
from decimal import Decimal

import pytest

from transactions_core import Connection, FetchIssue, ProviderUnavailableError
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, INVALID_HISTORY_CODE, parse_account_set


def test_parses_v2_connections_and_issues(v2_account_set):
    result = parse_account_set(v2_account_set)

    assert result.connections == [
        Connection(id="CON-1", name="Big Bank (personal)", institution_id="ORG-1", institution_url="bigbank.example")
    ]
    assert result.issues == [FetchIssue(code="con.auth", message="Reauthenticate with Big Bank", connection_id="CON-1")]


def test_parses_v2_account(v2_account_set):
    [account] = parse_account_set(v2_account_set).accounts

    assert account.id == "ACT-1"
    assert account.connection_id == "CON-1"
    assert account.currency == "CAD"
    assert account.balance == Decimal("1500.25")
    assert account.available_balance == Decimal("1400.00")
    assert account.balance_date == datetime(2026, 1, 1, tzinfo=UTC)
    assert account.extra == {"account-open-date": 978360153}


def test_parses_posted_transaction(v2_account_set):
    posted = parse_account_set(v2_account_set).transactions[0]

    assert posted.account_id == "ACT-1"
    assert posted.connection_id == "CON-1"
    assert posted.amount == Decimal("-33.29")
    assert posted.description == "COFFEE SHOP #12"
    assert posted.posted_at == datetime(2025, 12, 31, tzinfo=UTC)
    assert posted.transacted_at == datetime(2025, 12, 30, tzinfo=UTC)
    assert posted.occurred_at == posted.transacted_at
    assert posted.pending is False
    assert (posted.payee, posted.memo) == ("Coffee Shop", "Latte")
    assert posted.extra == {"category": "food"}


def test_pending_transaction_has_no_posted_date(v2_account_set):
    pending = parse_account_set(v2_account_set).transactions[1]

    assert pending.pending is True
    assert pending.posted_at is None
    assert pending.occurred_at is None


def test_unposted_transaction_is_pending_even_without_flag(v2_account_set):
    v2_account_set["accounts"][0]["transactions"][1].pop("pending")

    assert parse_account_set(v2_account_set).transactions[1].pending is True


def test_falls_back_to_v1_organizations_and_errors(v1_account_set):
    result = parse_account_set(v1_account_set)

    assert result.connections == [
        Connection(
            id="oldbank.example", name="Old Bank", institution_id="oldbank.example", institution_url="oldbank.example"
        )
    ]
    assert result.accounts[0].connection_id == "oldbank.example"
    assert result.transactions[0].connection_id == "oldbank.example"
    assert result.issues == [FetchIssue(code="gen.", message="Connection to Old Bank may need attention")]


def test_skips_malformed_account_and_reports_issue(v2_account_set):
    v2_account_set["accounts"].append({"id": "BROKEN", "conn_id": "CON-1"})

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert result.issues[-1].code == INVALID_DATA_CODE


@pytest.mark.parametrize("amount", ["not-a-number", "NaN", "Infinity", None])
def test_skips_transaction_with_invalid_amount(v2_account_set, amount):
    v2_account_set["accounts"][0]["transactions"][0]["amount"] = amount

    result = parse_account_set(v2_account_set)

    assert [t.id for t in result.transactions] == ["TXN-2"]
    assert result.issues[-1].code == INVALID_DATA_CODE


def test_rejects_non_object_payload():
    with pytest.raises(ProviderUnavailableError):
        parse_account_set(["not", "an", "account", "set"])


@pytest.mark.parametrize("key", ["connections", "accounts"])
@pytest.mark.parametrize("value", [None, {"not": "a list"}, "text"])
def test_non_list_top_level_collection_is_reported_not_raised(v2_account_set, key, value):
    v2_account_set[key] = value

    result = parse_account_set(v2_account_set)

    assert result.issues[-1].code == INVALID_DATA_CODE


@pytest.mark.parametrize("value", [None, {"not": "a list"}])
def test_non_list_transactions_keep_the_account_and_report_an_issue(v2_account_set, value):
    v2_account_set["accounts"][0]["transactions"] = value

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert result.transactions == []
    # Naming the account makes the sync keep its unseen pending transactions, and only its.
    assert (result.issues[-1].code, result.issues[-1].connection_id, result.issues[-1].account_id) == (
        INVALID_HISTORY_CODE,
        "CON-1",
        "ACT-1",
    )


def test_malformed_transaction_issue_names_its_account(v2_account_set):
    """An issue naming no account would mark every account's transaction list as possibly incomplete."""
    v2_account_set["accounts"][0]["transactions"][0]["amount"] = "not-a-number"

    issue = parse_account_set(v2_account_set).issues[-1]

    assert issue.code == INVALID_DATA_CODE
    assert (issue.connection_id, issue.account_id) == ("CON-1", "ACT-1")


def test_v1_malformed_transaction_issue_names_its_organization(v1_account_set):
    v1_account_set["accounts"][0]["transactions"].append({"id": "BROKEN"})

    issue = parse_account_set(v1_account_set).issues[-1]

    assert issue.code == INVALID_DATA_CODE
    assert issue.connection_id == "oldbank.example"
    assert issue.account_id == v1_account_set["accounts"][0]["id"]


@pytest.mark.parametrize(
    ("raw", "account_id"),
    [
        ({"id": "BROKEN", "conn_id": "CON-1"}, "BROKEN"),
        ({"id": 7, "conn_id": "CON-1"}, "7"),
        ({"conn_id": "CON-1"}, None),
        ({"id": None, "conn_id": "CON-1"}, None),
        ({"id": "", "conn_id": "CON-1"}, None),
        ({"id": True, "conn_id": "CON-1"}, None),
        ({"id": {"x": 1}, "conn_id": "CON-1"}, None),
        ("not an account", None),
    ],
)
def test_skipped_account_issue_names_the_account_only_when_it_has_an_id(v2_account_set, raw, account_id):
    v2_account_set["accounts"].append(raw)

    issue = parse_account_set(v2_account_set).issues[-1]

    assert (issue.code, issue.connection_id, issue.account_id) == (INVALID_DATA_CODE, None, account_id)


def test_top_level_collection_issue_stays_unscoped(v2_account_set):
    v2_account_set["accounts"] = "text"

    issue = parse_account_set(v2_account_set).issues[-1]

    assert (issue.code, issue.connection_id, issue.account_id) == (INVALID_DATA_CODE, None, None)


def test_account_without_transactions_key_has_no_issue(v2_account_set):
    del v2_account_set["accounts"][0]["transactions"]
    v2_account_set.pop("errlist")

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert result.issues == []


@pytest.mark.parametrize("key", ["errlist", "errors"])
def test_null_error_list_means_no_errors(v2_account_set, key):
    v2_account_set.pop("errlist")
    v2_account_set[key] = None

    assert parse_account_set(v2_account_set).issues == []


@pytest.mark.parametrize("code", ["client.invalid_data", "client.incomplete_history", "client.account_held"])
def test_server_error_codes_cannot_use_the_internal_prefix(v2_account_set, code):
    v2_account_set["errlist"] = [{"code": code, "msg": "Sign in again", "conn_id": "CON-1", "account_id": "ACT-1"}]

    assert parse_account_set(v2_account_set).issues == [
        FetchIssue(code="gen.", message="Sign in again", connection_id="CON-1", account_id="ACT-1")
    ]


def test_non_object_records_are_skipped(v2_account_set):
    v2_account_set["accounts"].append("not an account")
    v2_account_set["accounts"][0]["transactions"].append(42)

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    assert [issue.code for issue in result.issues[-2:]] == [INVALID_DATA_CODE, INVALID_DATA_CODE]
