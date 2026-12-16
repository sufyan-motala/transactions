import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
import respx

from transactions_core import (
    AuthenticationError,
    InvalidSetupTokenError,
    ProviderUnavailableError,
    SimpleFinProvider,
)
from transactions_core.providers.simplefin.parsing import INVALID_DATA_CODE, parse_account_set
from transactions_core.providers.simplefin.provider import MAX_REQUEST_RANGE, _request_windows

ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"
START = datetime(2026, 1, 1, tzinfo=UTC)


def _account(**overrides):
    account = {
        "id": "A1",
        "conn_id": "C1",
        "name": "Chequing",
        "currency": "CAD",
        "balance": "10.00",
        "balance-date": 1767225600,
    }
    return account | overrides


def _txn(**overrides):
    txn = {"id": "T1", "posted": 1767139200, "amount": "-1.00", "description": "x"}
    return txn | overrides


# --- parsing -----------------------------------------------------------------


def test_malformed_connection_is_skipped_with_issue_and_others_survive():
    payload = {
        "connections": [{"conn_id": "C0"}, {"conn_id": "C1", "name": "Bank", "org_id": "O1"}],
        "accounts": [],
    }
    result = parse_account_set(payload)

    assert [c.id for c in result.connections] == ["C1"]
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]
    assert "a connection" in result.issues[0].message


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "abc", None, [1]])
def test_non_finite_or_garbage_amounts_skip_only_that_transaction(bad):
    payload = {"accounts": [_account(transactions=[_txn(id="BAD", amount=bad), _txn(id="OK")])]}
    result = parse_account_set(payload)

    assert [t.id for t in result.transactions] == ["OK"]
    assert len(result.issues) == 1
    assert "Chequing" in result.issues[0].message


def test_account_with_bad_balance_is_skipped_along_with_its_transactions():
    payload = {"accounts": [_account(balance="NaN", transactions=[_txn()]), _account(id="A2")]}
    result = parse_account_set(payload)

    assert [a.id for a in result.accounts] == ["A2"]
    assert result.transactions == []
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


def test_amounts_keep_exact_decimal_precision():
    payload = {"accounts": [_account(balance="0.10", transactions=[_txn(amount="-0.1000001")])]}
    result = parse_account_set(payload)

    assert result.accounts[0].balance == Decimal("0.10")
    assert result.transactions[0].amount == Decimal("-0.1000001")


@pytest.mark.parametrize("payload", [None, [], "text", 5])
def test_non_object_payload_is_unavailable(payload):
    with pytest.raises(ProviderUnavailableError):
        parse_account_set(payload)


@pytest.mark.parametrize("key", ["errlist", "errors"])
def test_non_list_error_fields_become_an_issue(key):
    result = parse_account_set({key: "boom", "accounts": []})

    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


def test_errlist_wins_over_v1_errors_and_tolerates_missing_fields():
    payload = {"errlist": [{}, "junk", {"code": "con.auth", "msg": "Reauth", "conn_id": 7}], "errors": ["old"]}
    result = parse_account_set(payload)

    assert [(i.code, i.message, i.connection_id) for i in result.issues] == [
        ("gen.", "Unknown error", None),
        ("con.auth", "Reauth", "7"),
    ]


def test_v1_account_without_org_is_skipped():
    raw = _account()
    del raw["conn_id"]
    result = parse_account_set({"accounts": [raw]})

    assert result.accounts == []
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


@pytest.mark.xfail(strict=True, reason="BUG: a null v1 `org` raises AttributeError, failing the whole fetch")
def test_v1_account_with_null_org_is_skipped_not_fatal():
    raw = _account() | {"org": None}
    del raw["conn_id"]
    result = parse_account_set({"accounts": [raw, _account(id="A2", conn_id="C1")]})

    assert [a.id for a in result.accounts] == ["A2"]


@pytest.mark.parametrize("junk", [None, 5, "text", ["x"]])
def test_non_object_records_are_skipped_with_issues(junk):
    payload = {"connections": [junk], "accounts": [junk, _account(transactions=[junk, _txn()])]}
    result = parse_account_set(payload)

    assert [a.id for a in result.accounts] == ["A1"]
    assert [t.id for t in result.transactions] == ["T1"]
    assert len(result.issues) == 3


@pytest.mark.xfail(strict=True, reason="BUG: a null conn_id becomes the connection id 'None', matching no connection")
def test_account_with_null_conn_id_is_not_attached_to_a_phantom_connection():
    result = parse_account_set({"accounts": [_account(conn_id=None)]})

    assert all(a.connection_id != "None" for a in result.accounts)


def test_v1_organization_falls_back_to_sfin_url_for_identity():
    raw = _account() | {"org": {"sfin-url": "https://sfin.example"}}
    del raw["conn_id"]
    result = parse_account_set({"accounts": [raw]})

    (connection,) = result.connections
    assert connection.id == connection.name == connection.institution_id == "https://sfin.example"
    assert result.accounts[0].connection_id == "https://sfin.example"


def test_transaction_with_zero_posted_and_pending_flag_semantics():
    payload = {
        "accounts": [
            _account(
                transactions=[
                    _txn(id="P0", posted=0),
                    _txn(id="P1", pending=True),
                    _txn(id="P2", pending="yes"),
                    _txn(id="P3", transacted_at=0),
                ]
            )
        ]
    }
    by_id = {t.id: t for t in parse_account_set(payload).transactions}

    assert by_id["P0"].pending and by_id["P0"].posted_at is None
    assert by_id["P1"].pending
    assert not by_id["P2"].pending  # only a real boolean true counts
    assert by_id["P3"].transacted_at is None
    assert by_id["P1"].posted_at is not None and by_id["P1"].posted_at.tzinfo is not None


def test_non_dict_extra_is_ignored():
    result = parse_account_set({"accounts": [_account(extra=["x"], transactions=[_txn(extra="y")])]})
    assert result.accounts[0].extra == {}
    assert result.transactions[0].extra == {}


@pytest.mark.parametrize("key", ["connections", "accounts"])
def test_non_list_collections_become_issues_not_errors(key):
    result = parse_account_set({key: None})
    assert [i.code for i in result.issues] == [INVALID_DATA_CODE]


# --- request windows -----------------------------------------------------------


def test_request_windows_cover_range_without_gaps_newest_first():
    end = START + timedelta(days=200)
    windows = _request_windows(START, end)

    assert windows[0][1] == end
    assert windows[-1][0] == START
    assert all(e - s <= MAX_REQUEST_RANGE for s, e in windows)
    assert all(windows[i][0] == windows[i + 1][1] for i in range(len(windows) - 1))
    assert len(windows) == 3


def test_request_windows_exact_multiple_and_empty_range():
    assert len(_request_windows(START, START + MAX_REQUEST_RANGE)) == 1
    assert len(_request_windows(START, START + 2 * MAX_REQUEST_RANGE)) == 2
    assert _request_windows(START, START) == [(START, START)]
    # start after end still yields one window so balances are fetched
    assert len(_request_windows(START + timedelta(days=1), START)) == 1


# --- provider ----------------------------------------------------------------


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as client:
        yield client


pytestmark = pytest.mark.anyio


def _token(url: str) -> str:
    return base64.b64encode(url.encode()).decode()


@pytest.mark.parametrize(
    "token",
    ["!!!not base64!!!", base64.b64encode(b"\xff\xfe\xfd").decode(), _token("https://[::1"), ""],
)
async def test_connect_rejects_undecodable_tokens_without_network(token, client):
    with respx.mock(assert_all_called=False) as router, pytest.raises(InvalidSetupTokenError):
        await SimpleFinProvider.connect(token, client)
    assert not router.calls


async def test_connect_rejects_http_claim_url(client):
    with pytest.raises(InvalidSetupTokenError, match="HTTPS"):
        await SimpleFinProvider.connect(_token("http://bridge.example/claim"), client)


@pytest.mark.parametrize(
    "access_url",
    ["", "not a url", "http://u:p@bridge.example/sf", "https://bridge.example/sf", "https://u@bridge.example/sf"],
)
async def test_connect_rejects_bad_access_url_without_leaking_it(access_url, client):
    with respx.mock() as router:
        router.post("https://bridge.example/claim").respond(200, text=access_url)
        with pytest.raises(ProviderUnavailableError) as excinfo:
            await SimpleFinProvider.connect(_token("https://bridge.example/claim"), client)
    assert access_url not in str(excinfo.value) or access_url == ""


async def test_connect_strips_whitespace_from_access_url(client):
    with respx.mock() as router:
        router.post("https://bridge.example/claim").respond(200, text="  https://u:p@bridge.example/sf\n")
        credentials = await SimpleFinProvider.connect("  " + _token("https://bridge.example/claim") + "\n", client)
    assert credentials == {"access_url": "https://u:p@bridge.example/sf"}


async def test_connect_refuses_access_url_pointing_to_private_host(client, dns):
    dns["internal.example"] = ["10.0.0.9"]
    with respx.mock() as router:
        router.post("https://bridge.example/claim").respond(200, text="https://u:p@internal.example/sf")
        with pytest.raises(Exception, match="private") as excinfo:
            await SimpleFinProvider.connect(_token("https://bridge.example/claim"), client)
    assert "u:p" not in str(excinfo.value)


@pytest.mark.parametrize("credentials", [{}, {"access_url": "http://u:p@bridge.example/sf"}, {"access_url": "junk"}])
async def test_fetch_with_invalid_stored_credentials_is_authentication_error(credentials, client):
    with pytest.raises(AuthenticationError):
        await SimpleFinProvider(credentials, client).fetch(START)


async def test_fetch_rejects_naive_datetimes(client):
    provider = SimpleFinProvider({"access_url": "https://u:p@bridge.example/sf"}, client)
    with pytest.raises(ValueError, match="timezone-aware"):
        await provider.fetch(datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="timezone-aware"):
        await provider.fetch(START, datetime(2026, 2, 1))


async def test_fetch_long_range_requests_each_window_and_merges_newest_wins(client):
    provider = SimpleFinProvider({"access_url": "https://u:p@bridge.example/sf"}, client)
    end = START + timedelta(days=100)
    newest = {"accounts": [_account(balance="2.00", transactions=[_txn(id="DUP", amount="-2"), _txn(id="N")])]}
    oldest = {"accounts": [_account(balance="1.00", transactions=[_txn(id="DUP", amount="-1"), _txn(id="O")])]}
    with respx.mock() as router:
        route = router.get("https://bridge.example/sf/accounts").mock(
            side_effect=[httpx.Response(200, json=newest), httpx.Response(200, json=oldest)]
        )
        result = await provider.fetch(START, end)

    assert route.call_count == 2
    first, second = (call.request.url.params for call in route.calls)
    assert first["end-date"] == str(int(end.timestamp()))
    assert second["start-date"] == str(int(START.timestamp()))
    assert first["start-date"] == second["end-date"]
    assert route.calls[0].request.headers["authorization"].startswith("Basic ")
    assert [a.balance for a in result.accounts] == [Decimal("2.00")]
    amounts = {t.id: t.amount for t in result.transactions}
    assert amounts == {"DUP": Decimal("-2"), "N": Decimal("-1.00"), "O": Decimal("-1.00")}


async def test_fetch_refuses_host_that_now_resolves_privately(client, dns):
    provider = SimpleFinProvider({"access_url": "https://u:p@bridge.example/sf"}, client)
    dns["bridge.example"] = ["192.168.1.5"]
    with respx.mock(assert_all_called=False) as router:
        route = router.get("https://bridge.example/sf/accounts")
        with pytest.raises(Exception, match="private"):
            await provider.fetch(START)
    assert not route.called


@pytest.mark.parametrize("body", [b"<html>", b"", b"{"])
async def test_fetch_invalid_json_is_unavailable(body, client):
    provider = SimpleFinProvider({"access_url": "https://u:p@bridge.example/sf"}, client)
    with respx.mock() as router:
        router.get("https://bridge.example/sf/accounts").respond(200, content=body)
        with pytest.raises(ProviderUnavailableError, match="JSON"):
            await provider.fetch(START)


async def test_fetch_transport_error_does_not_leak_credentials(client):
    provider = SimpleFinProvider({"access_url": "https://user:s3cret@bridge.example/sf"}, client)
    with respx.mock() as router:
        router.get("https://bridge.example/sf/accounts").mock(side_effect=httpx.ConnectTimeout("t"))
        with pytest.raises(ProviderUnavailableError) as excinfo:
            await provider.fetch(START)
    assert "s3cret" not in str(excinfo.value)
    assert "s3cret" not in repr(excinfo.value.__cause__)


async def test_claim_transport_error_is_unavailable(client):
    with respx.mock() as router:
        router.post("https://bridge.example/claim").mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(ProviderUnavailableError, match="claim"):
            await SimpleFinProvider.connect(_token("https://bridge.example/claim"), client)


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_claim_server_errors_are_unavailable_and_report_status(status, client):
    with respx.mock() as router:
        router.post("https://bridge.example/claim").respond(status)
        with pytest.raises(ProviderUnavailableError, match=str(status)):
            await SimpleFinProvider.connect(_token("https://bridge.example/claim"), client)


async def test_claim_403_means_token_already_claimed(client):
    with respx.mock() as router:
        router.post("https://bridge.example/claim").respond(403)
        with pytest.raises(InvalidSetupTokenError, match="already claimed"):
            await SimpleFinProvider.connect(_token("https://bridge.example/claim"), client)


async def test_unparseable_stored_access_url_is_authentication_error(client):
    with pytest.raises(AuthenticationError) as excinfo:
        await SimpleFinProvider({"access_url": "https://u:p@[::1/x"}, client).fetch(START)
    assert "u:p" not in str(excinfo.value)
