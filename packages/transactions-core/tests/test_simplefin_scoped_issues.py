"""Which connection and account each skipped-record issue names.

The web sync keeps an account's unseen pending transactions only while an issue may
cover that account, so the scope of these issues decides what gets pruned.
"""

import copy

import pytest

from transactions_core import FetchIssue
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, INVALID_HISTORY_CODE, parse_account_set


def _invalid(result) -> list[tuple[str | None, str | None]]:
    """The (connection_id, account_id) of every invalid-data issue, in order."""
    return [
        (issue.connection_id, issue.account_id)
        for issue in result.issues
        if issue.code in (INVALID_DATA_CODE, INVALID_HISTORY_CODE)
    ]


def _second_account(v2_account_set, **overrides) -> dict:
    account = copy.deepcopy(v2_account_set["accounts"][0])
    account.update({"id": "ACT-2", "name": "Savings"}, **overrides)
    for index, transaction in enumerate(account["transactions"]):
        transaction["id"] = f"TXN-2-{index}"
    return account


def test_malformed_transaction_is_scoped_to_its_own_account_only(v2_account_set):
    v2_account_set["accounts"].append(_second_account(v2_account_set))
    v2_account_set["accounts"][1]["transactions"][0]["amount"] = "not-a-number"

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1", "ACT-2"]
    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2", "TXN-2-1"]
    assert _invalid(result) == [("CON-1", "ACT-2")]


def test_each_malformed_transaction_gets_its_own_scoped_issue(v2_account_set):
    v2_account_set["accounts"].append(_second_account(v2_account_set))
    v2_account_set["accounts"][0]["transactions"].append({"id": "BROKEN-1"})
    v2_account_set["accounts"][1]["transactions"].extend([None, {"id": "BROKEN-2"}])

    result = parse_account_set(v2_account_set)

    assert _invalid(result) == [("CON-1", "ACT-1"), ("CON-1", "ACT-2"), ("CON-1", "ACT-2")]


def test_transaction_issue_uses_the_accounts_own_connection(v2_account_set):
    v2_account_set["connections"].append(
        {"conn_id": "CON-2", "name": "Other Bank", "org_id": "ORG-2", "sfin_url": "https://sfin.example"}
    )
    v2_account_set["accounts"].append(_second_account(v2_account_set, conn_id="CON-2"))
    v2_account_set["accounts"][1]["transactions"][1]["posted"] = "yesterday"

    assert _invalid(parse_account_set(v2_account_set)) == [("CON-2", "ACT-2")]


def test_transaction_issue_scope_uses_stringified_numeric_ids(v2_account_set):
    """The scope must match the parsed account's ids, which are strings, not the raw JSON values."""
    account = v2_account_set["accounts"][0]
    account["id"] = 42
    account["conn_id"] = 7
    account["transactions"][0]["amount"] = None

    result = parse_account_set(v2_account_set)

    assert (result.accounts[0].connection_id, result.accounts[0].id) == ("7", "42")
    assert _invalid(result) == [("7", "42")]


def test_string_transactions_value_is_scoped_and_not_walked(v2_account_set):
    v2_account_set["accounts"][0]["transactions"] = "TXN-1"

    result = parse_account_set(v2_account_set)

    assert result.transactions == []
    assert _invalid(result) == [("CON-1", "ACT-1")]


@pytest.mark.parametrize("value", [None, "text", {"not": "a list"}, 5])
def test_v1_non_list_transactions_issue_names_organization_and_account(v1_account_set, value):
    v1_account_set["accounts"][0]["transactions"] = value

    result = parse_account_set(v1_account_set)

    assert [account.id for account in result.accounts] == ["ACT-9"]
    assert _invalid(result) == [("oldbank.example", "ACT-9")]


def test_v1_transaction_issue_uses_organization_id_over_domain(v1_account_set):
    v1_account_set["accounts"][0]["org"]["id"] = "ORG-9"
    v1_account_set["accounts"][0]["transactions"][0]["posted"] = "never"

    assert _invalid(parse_account_set(v1_account_set)) == [("ORG-9", "ACT-9")]


def test_v1_issues_for_accounts_of_different_organizations_are_kept_apart(v1_account_set):
    other = copy.deepcopy(v1_account_set["accounts"][0])
    other["org"] = {"domain": "newbank.example", "sfin-url": "https://sfin.example"}
    other["id"] = "ACT-10"
    other["transactions"] = [{"id": "BROKEN"}]
    v1_account_set["accounts"].append(other)

    result = parse_account_set(v1_account_set)

    assert [t.id for t in result.transactions] == ["TXN-9"]
    assert _invalid(result) == [("newbank.example", "ACT-10")]


@pytest.mark.parametrize(
    ("raw", "account_id"),
    [
        # A v1 account whose organization is unusable.
        ({"id": "ACT-V1", "org": "not an object"}, "ACT-V1"),
        ({"id": "ACT-V1", "org": {"name": "No sfin-url"}}, "ACT-V1"),
        ({"id": "ACT-V1"}, "ACT-V1"),
        # A v2 account with a null connection id.
        ({"id": "ACT-NULL", "conn_id": None}, "ACT-NULL"),
        # Zero and negative ints are still usable ids; False is a bool, not an int.
        ({"id": 0, "conn_id": "CON-1"}, "0"),
        ({"id": -3, "conn_id": "CON-1"}, "-3"),
        ({"id": False, "conn_id": "CON-1"}, None),
        ({"id": 1.5, "conn_id": "CON-1"}, None),
        ({"id": ["ACT-1"], "conn_id": "CON-1"}, None),
        (None, None),
        (["ACT-1"], None),
    ],
)
def test_skipped_account_names_only_its_own_usable_id_and_never_a_connection(v2_account_set, raw, account_id):
    v2_account_set["accounts"].append(raw)

    result = parse_account_set(v2_account_set)

    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert _invalid(result) == [(None, account_id)]


def test_skipped_account_with_transactions_reports_one_issue_and_no_transaction_issues(v2_account_set):
    broken = _second_account(v2_account_set, balance="not-a-number")
    broken["transactions"].append({"id": "BROKEN"})
    v2_account_set["accounts"].append(broken)

    result = parse_account_set(v2_account_set)

    assert [t.id for t in result.transactions] == ["TXN-1", "TXN-2"]
    assert _invalid(result) == [(None, "ACT-2")]


def test_skipped_account_does_not_name_the_connection_its_conn_id_points_to(v2_account_set):
    """A connection id would make the sync keep pending transactions in all of that connection's accounts."""
    v2_account_set["accounts"].append({"id": "ACT-2", "conn_id": "CON-1", "name": "Savings"})

    [issue] = [issue for issue in parse_account_set(v2_account_set).issues if issue.code == INVALID_DATA_CODE]

    assert issue.connection_id is None


def test_malformed_connection_record_is_scoped_to_its_conn_id(v2_account_set):
    """Unscoped, one bad connection record stopped pending cleanup for every account on the link."""
    v2_account_set["connections"].append({"conn_id": "CON-2", "name": "Missing org_id"})
    v2_account_set["accounts"].append(_second_account(v2_account_set, conn_id="CON-2"))

    result = parse_account_set(v2_account_set)

    assert [connection.id for connection in result.connections] == ["CON-1"]
    # Its accounts are still returned; only the connection's own details are missing.
    assert [(account.connection_id, account.id) for account in result.accounts] == [
        ("CON-1", "ACT-1"),
        ("CON-2", "ACT-2"),
    ]
    assert _invalid(result) == [("CON-2", None)]


def test_malformed_connection_with_numeric_conn_id_is_scoped_as_a_string(v2_account_set):
    v2_account_set["connections"].append({"conn_id": 7})

    assert _invalid(parse_account_set(v2_account_set)) == [("7", None)]


@pytest.mark.parametrize(
    "raw",
    ["text", None, {"name": "No conn_id"}, {"conn_id": None}, {"conn_id": ""}, {"conn_id": True}, {"conn_id": []}],
)
def test_malformed_connection_without_a_usable_conn_id_stays_unscoped(v2_account_set, raw):
    v2_account_set["connections"].append(raw)

    assert _invalid(parse_account_set(v2_account_set)) == [(None, None)]


@pytest.mark.parametrize("key", ["connections", "accounts"])
@pytest.mark.parametrize("value", [None, {"not": "a list"}, "text", 0])
def test_non_list_top_level_collections_stay_unscoped(v2_account_set, key, value):
    v2_account_set[key] = value

    assert _invalid(parse_account_set(v2_account_set)) == [(None, None)]


@pytest.mark.parametrize(("key", "value"), [("errlist", "text"), ("errlist", {"code": "x"}), ("errors", "text")])
def test_non_list_error_lists_stay_unscoped(v2_account_set, key, value):
    v2_account_set.pop("errlist")
    v2_account_set[key] = value

    assert _invalid(parse_account_set(v2_account_set)) == [(None, None)]


def test_provider_reported_issues_keep_their_own_scope_alongside_skipped_records(v2_account_set):
    v2_account_set["errlist"].append({"code": "act.missingdata", "msg": "Incomplete", "account_id": "ACT-1"})
    v2_account_set["accounts"][0]["transactions"].append({"id": "BROKEN"})

    issues = parse_account_set(v2_account_set).issues

    assert issues[:2] == [
        FetchIssue(code="con.auth", message="Reauthenticate with Big Bank", connection_id="CON-1"),
        FetchIssue(code="act.missingdata", message="Incomplete", account_id="ACT-1"),
    ]
    assert [(i.code, i.connection_id, i.account_id) for i in issues[2:]] == [(INVALID_DATA_CODE, "CON-1", "ACT-1")]


def test_well_formed_account_set_has_no_invalid_data_issues(v2_account_set, v1_account_set):
    assert _invalid(parse_account_set(v2_account_set)) == []
    assert _invalid(parse_account_set(v1_account_set)) == []


@pytest.mark.parametrize(("conn_id", "expected"), [(0, "0"), (-3, "-3"), ("0", "0"), (" ", " ")])
def test_malformed_connection_with_edge_case_usable_conn_id_is_scoped(v2_account_set, conn_id, expected):
    v2_account_set["connections"].append({"conn_id": conn_id, "name": "Missing org_id"})

    [issue] = [issue for issue in parse_account_set(v2_account_set).issues if issue.code == INVALID_DATA_CODE]

    assert (issue.connection_id, issue.account_id) == (expected, None)


@pytest.mark.parametrize("conn_id", [False, 1.5, {"id": "CON-2"}, ["CON-2"]])
def test_malformed_connection_with_non_str_non_int_conn_id_stays_unscoped(v2_account_set, conn_id):
    v2_account_set["connections"].append({"conn_id": conn_id})

    assert _invalid(parse_account_set(v2_account_set)) == [(None, None)]


def test_malformed_connection_keeps_its_accounts_transactions_and_their_issue_scope(v2_account_set):
    v2_account_set["connections"].append({"conn_id": 7, "name": "Missing org_id"})
    second = _second_account(v2_account_set, conn_id=7)
    second["transactions"].append({"id": "BROKEN"})
    v2_account_set["accounts"].append(second)

    result = parse_account_set(v2_account_set)

    assert [connection.id for connection in result.connections] == ["CON-1"]
    assert [(t.connection_id, t.account_id, t.id) for t in result.transactions] == [
        ("CON-1", "ACT-1", "TXN-1"),
        ("CON-1", "ACT-1", "TXN-2"),
        ("7", "ACT-2", "TXN-2-0"),
        ("7", "ACT-2", "TXN-2-1"),
    ]
    assert _invalid(result) == [("7", None), ("7", "ACT-2")]


def test_each_malformed_connection_is_scoped_to_its_own_conn_id(v2_account_set):
    v2_account_set["connections"].extend(
        [{"conn_id": "CON-2"}, "text", {"conn_id": "CON-3", "name": "No org", "sfin_url": "https://sfin.example"}]
    )

    result = parse_account_set(v2_account_set)

    assert [connection.id for connection in result.connections] == ["CON-1"]
    assert _invalid(result) == [("CON-2", None), (None, None), ("CON-3", None)]


def test_malformed_connection_issue_is_invalid_data_and_mentions_a_connection(v2_account_set):
    v2_account_set["connections"].append({"conn_id": "CON-2"})

    [issue] = [issue for issue in parse_account_set(v2_account_set).issues if issue.connection_id == "CON-2"]

    assert issue.code == INVALID_DATA_CODE
    assert issue.account_id is None
    assert "connection" in issue.message
