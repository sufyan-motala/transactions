"""Hostile SimpleFIN responses must not exhaust memory or stall the event loop, and large real ones must still sync.

A few bytes of JSON can become a hundred times as many bytes of Python objects, so a limit on
the size of the body is not enough.
"""

import asyncio
import json
import threading
import time
import tracemalloc
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from transactions_core import FetchResult, ProviderUnavailableError, SimpleFinProvider
from transactions_core.providers.simplefin import provider as simplefin
from transactions_core.providers.simplefin.parsing import parse_account_set

ACCESS_URL = "https://user:pass@bridge.example/simplefin"
ACCOUNTS_URL = "https://bridge.example/simplefin/accounts"
END = datetime(2026, 4, 1, tzinfo=UTC)
START = END - timedelta(days=90)
EMPTY = {"errlist": [], "connections": [], "accounts": []}

pytestmark = pytest.mark.anyio


@pytest.fixture
async def provider():
    async with httpx.AsyncClient() as client:
        yield SimpleFinProvider({"access_url": ACCESS_URL}, client)


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as router:
        yield router


def _account(**fields: object) -> dict[str, object]:
    return {
        "id": "ACT-1",
        "conn_id": "CON-1",
        "name": "Chequing",
        "currency": "CAD",
        "balance": "1.00",
        "balance-date": int(END.timestamp()),
        **fields,
    }


def _transaction(number: int) -> dict[str, object]:
    """As verbose as SimpleFIN Bridge's, plus an ``extra``."""
    posted = int(START.timestamp()) + number
    return {
        "id": f"TRN-{number:08d}-1c2d-4e5f-8a9b-0123456789ab",
        "posted": posted,
        "transacted_at": posted,
        "amount": f"-{number % 900}.{number % 100:02d}",
        "description": f"POINT OF SALE PURCHASE, STORE #{number}, TORONTO, ON",
        "payee": f"Store {number}",
        "memo": "Card ending 0000, contactless",
        "mcc": "5411",
        "extra": {"category": "Groceries", "city": "Toronto", "country": "CA"},
    }


async def test_a_very_large_90_day_sync_is_within_the_limits(provider, router):
    # 25 accounts with 1,000 transactions each: 277 a day, every day, for one setup token.
    accounts = [
        _account(id=f"ACT-{a}", transactions=[_transaction(a * 1000 + i) for i in range(1000)]) for a in range(25)
    ]
    router.get(url__startswith=ACCOUNTS_URL).respond(json={**EMPTY, "accounts": accounts})

    result = await provider.fetch(START, END)

    assert len(result.accounts) == 25
    assert len(result.transactions) == 25_000
    assert result.issues == []


async def test_a_response_with_too_many_values_is_refused(provider, router, monkeypatch):
    monkeypatch.setattr(simplefin, "MAX_ACCOUNTS_VALUES", 1000)
    route = router.get(url__startswith=ACCOUNTS_URL).respond(content=b'{"x":[' + b",".join([b"{}"] * 1000) + b"]}")

    with pytest.raises(ProviderUnavailableError, match="too many values"):
        await provider.fetch(START, END)
    # Not transient: asking again would only download the same body.
    assert route.call_count == 1


async def test_small_values_are_refused_long_before_the_size_limit(provider, router):
    # 3 MB, well under the size limit, but over a million objects.
    body = b'{"x":[' + b",".join([b"{}"] * 1_000_000) + b"]}"
    assert len(body) < simplefin.MAX_ACCOUNTS_BYTES
    router.get(url__startswith=ACCOUNTS_URL).respond(content=body)

    with pytest.raises(ProviderUnavailableError, match="too many values"):
        await provider.fetch(START, END)


@pytest.mark.parametrize("key", ["accounts", "connections"])
async def test_a_response_with_too_many_accounts_or_connections_is_refused(provider, router, key):
    """Matching accounts that moved compares them with each other, so their number must stay sane."""
    records = {
        "accounts": [_account(id=f"ACT-{n}") for n in range(1001)],
        "connections": [{"conn_id": f"CON-{n}", "name": "Bank", "org_id": "bank"} for n in range(1001)],
    }[key]
    route = router.get(url__startswith=ACCOUNTS_URL).respond(json={**EMPTY, key: records})

    with pytest.raises(ProviderUnavailableError, match=f"too many {key} \\(over 1,000\\)"):
        await provider.fetch(START, END)
    assert route.call_count == 1

    route.respond(json={**EMPTY, key: records[:1000]})
    result = await provider.fetch(START, END)
    assert len(getattr(result, key)) == 1000
    assert result.issues == []


async def test_a_response_over_16_mib_is_refused(provider, router):
    body = json.dumps(EMPTY).encode() + b" " * (16 * 1024 * 1024)
    router.get(url__startswith=ACCOUNTS_URL).respond(content=body)

    with pytest.raises(ProviderUnavailableError, match=r"too large \(over 16 MiB\)"):
        await provider.fetch(START, END)


def test_malformed_transactions_share_one_issue():
    # Each used to hold its own copy of the account's name: 1 MB of name and 1,000 bad records took 1 GB.
    payload = {**EMPTY, "accounts": [_account(name="n" * 10_000, transactions=[0] * 50)]}

    issues = parse_account_set(payload).issues

    assert len(issues) == 50
    assert len({id(issue.message) for issue in issues}) == 1
    assert (issues[0].connection_id, issues[0].account_id) == ("CON-1", "ACT-1")


def test_a_long_name_is_shortened_in_issues_but_not_in_the_account():
    name = "n" * 10_000
    payload = {**EMPTY, "accounts": [_account(name=name, transactions=[0]), _account(name=name, transactions=None)]}

    result = parse_account_set(payload)

    assert [account.name for account in result.accounts] == [name, name]
    assert len(result.issues) == 2
    assert all(len(issue.message) < 300 for issue in result.issues)


@pytest.mark.parametrize("value", [[], {}, ["x"], {"x": "y"}])
def test_a_list_or_object_is_blank_text_but_not_an_id(value):
    """Its Python form is meaningless to show, and can be many times larger than its JSON."""
    good, bad = _transaction(1), _transaction(2)
    payload = {
        "errlist": [{"code": value, "msg": value}, {"code": value, "msg": "Down", "conn_id": "CON-1"}],
        "connections": [{"conn_id": "CON-1", "name": value, "org_id": "o"}],
        "accounts": [
            _account(id=value),
            _account(transactions=[good | dict.fromkeys(("description", "payee", "memo"), value), bad | {"id": value}]),
        ],
    }

    result = parse_account_set(payload)

    # A transaction or account is never lost over its text.
    assert [(t.id, t.description, t.payee, t.memo) for t in result.transactions] == [(good["id"], "", None, None)]
    assert [connection.name for connection in result.connections] == [""]
    assert [account.id for account in result.accounts] == ["ACT-1"]
    assert [(i.code, i.message, i.connection_id) for i in result.issues[:2]] == [
        ("gen.", "Unknown error", None),
        ("gen.", "Down", "CON-1"),
    ]
    assert len(result.issues) == 4


WIDE = "\x7f" * 1_000_000 + "\N{GRINNING FACE}"
"""``repr()`` writes each \x7f as 4 characters, and the emoji makes every character take 4 bytes."""


@pytest.mark.parametrize(
    "fields",
    [
        {"name": [WIDE]},
        {"balance-date": WIDE},
        {"balance": "NaN1" + "\x85" * 1_000_000 + "\N{MATHEMATICAL BOLD DIGIT ONE}"},
        {"transactions": [_transaction(1) | {"posted": WIDE}]},
    ],
    ids=["name", "balance-date", "balance", "posted"],
)
def test_a_malformed_field_does_not_multiply_in_memory(fields):
    payload = {**EMPTY, "accounts": [_account(**fields)]}

    tracemalloc.start()
    try:
        parse_account_set(payload)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 1_000_000


async def test_responses_are_parsed_off_the_event_loop_one_at_a_time(provider, router, monkeypatch):
    router.get(url__startswith=ACCOUNTS_URL).respond(json=EMPTY)
    threads: list[int] = []
    running = most = 0

    def parse(payload: object) -> FetchResult:
        nonlocal running, most
        running += 1
        most = max(most, running)
        threads.append(threading.get_ident())
        time.sleep(0.02)  # Long enough for parses in other threads to overlap.
        running -= 1
        return FetchResult(connections=[], accounts=[], transactions=[], issues=[])

    monkeypatch.setattr(simplefin, "parse_account_set", parse)
    await asyncio.gather(*(provider.fetch(START, END) for _ in range(5)))

    assert len(threads) == 5
    assert threading.get_ident() not in threads
    assert most == 1
