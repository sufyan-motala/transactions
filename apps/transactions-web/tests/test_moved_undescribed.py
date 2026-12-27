"""A server moving to SimpleFIN v2 may answer at first without describing a connection, so no move can be recognised."""

import sys
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from transactions_core import FetchIssue, ProviderError
from transactions_core.providers.simplefin.parsing import parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
CONNECTION = {"conn_id": "CON-9", "name": "Bank", "org_id": "bank.com", "org_url": "https://bank.com"}
GOOD = {"connections": [CONNECTION]}
NAMELESS = {key: value for key, value in CONNECTION.items() if key != "name"}
BAD_CONNECTIONS = [{"connections": [NAMELESS]}, {"connections": []}, {}, {"connections": None}]
BAD_IDS = ["no name", "empty list", "no list", "null list"]


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


def _account(account_id: str = "A1", currency: str = "CAD", balance: str = "100", pending: bool = False) -> dict:
    posted = int((NOW - timedelta(days=3)).timestamp())
    transactions = [{"id": f"T{i}", "posted": posted, "amount": "-5", "description": "x"} for i in range(3)]
    if pending:
        transactions.append({"id": "P", "posted": 0, "transacted_at": posted, "amount": "-1", "description": "p"})
    return {
        "id": account_id,
        "name": "Chequing",
        "currency": currency,
        "balance": balance,
        "balance-date": posted,
        "transactions": transactions,
    }


def _v1(*accounts: dict) -> dict:
    org = {"domain": "bank.com", "sfin-url": "https://bridge.example/s"}
    return {"accounts": [account | {"org": org} for account in accounts]}


def _v2(*accounts: dict, **described) -> dict:
    return {"accounts": [account | {"conn_id": "CON-9"} for account in accounts], **described}


async def _connect(sync_service, user_id, fake_provider, payload: dict) -> None:
    fake_provider.result = parse_account_set(payload)
    await sync_service.connect(user_id, "fake", "token")


def _link_id(engine) -> int:
    with Session(engine) as session:
        return session.scalars(select(Link.id)).one()


async def _sync(sync_service, engine, fake_provider, payload: dict) -> None:
    fake_provider.result = parse_account_set(payload)
    await sync_service.sync_link(_link_id(engine))


def _accounts(engine) -> list[tuple[str, str, int]]:
    """(connection id, account id, balance) of each stored account."""
    with Session(engine) as session:
        rows = session.execute(
            select(Connection.external_id, Account.external_id, Account.balance).join(Account).order_by(Account.id)
        )
        return [(connection, account, int(balance)) for connection, account, balance in rows]


def _transaction_count(engine) -> int:
    with Session(engine) as session:
        return len(session.scalars(select(Transaction.id)).all())


def _stored_link(engine) -> Link:
    with Session(engine) as session:
        return session.scalars(select(Link)).one()


@pytest.mark.parametrize("bad", BAD_CONNECTIONS, ids=BAD_IDS)
async def test_a_moved_account_waits_for_its_connection_to_be_described(
    sync_service, engine, user_id, fake_provider, bad
):
    await _connect(sync_service, user_id, fake_provider, _v1(_account(pending=True)))

    await _sync(sync_service, engine, fake_provider, _v2(_account(balance="90"), **bad))

    assert _accounts(engine) == [("bank.com", "A1", 100)]
    assert _transaction_count(engine) == 4  # The pending one too: nothing shows that it vanished.
    link = _stored_link(engine)
    assert any("Chequing" in issue for issue in link.sync_issues)
    assert not link.history_incomplete

    await _sync(sync_service, engine, fake_provider, _v2(_account(balance="90"), **GOOD))

    assert _accounts(engine) == [("CON-9", "A1", 90)]
    assert _transaction_count(engine) == 3
    assert _stored_link(engine).sync_issues == []


async def test_a_held_account_costs_no_extra_request(sync_service, engine, user_id, fake_provider):
    await _connect(sync_service, user_id, fake_provider, _v1(_account()))
    fake_provider.fetch_starts.clear()

    await _sync(sync_service, engine, fake_provider, _v2(_account()))

    assert len(fake_provider.fetch_starts) == 1


async def test_it_is_held_if_only_the_longer_fetch_lacks_the_description(
    sync_service, engine, user_id, fake_provider, monkeypatch
):
    await _connect(sync_service, user_id, fake_provider, _v1(_account()))
    # Another new account asks for the longer fetch, whose answer describes nothing.
    answers = [parse_account_set(_v2(_account(), _account("A2"), **GOOD)), parse_account_set(_v2(_account()))]

    async def fetch(self, start, end=None):
        return answers.pop(0)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.sync_link(_link_id(engine))

    assert not answers
    assert _accounts(engine) == [("bank.com", "A1", 100)]


@pytest.mark.parametrize("account", [_account("A2"), _account(currency="USD")], ids=["other id", "other currency"])
async def test_an_account_unlike_any_stored_is_added_without_a_description(
    sync_service, engine, user_id, fake_provider, account
):
    await _connect(sync_service, user_id, fake_provider, _v1(_account()))

    await _sync(sync_service, engine, fake_provider, _v2(account))

    assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com", "CON-9"]


async def test_a_first_sync_without_descriptions_stores_everything(sync_service, engine, user_id, fake_provider):
    await _connect(sync_service, user_id, fake_provider, _v2(_account()))
    await _sync(sync_service, engine, fake_provider, _v2(_account(balance="90")))

    assert _accounts(engine) == [("CON-9", "A1", 90)]
    assert _transaction_count(engine) == 3
    assert _stored_link(engine).sync_issues == []


async def test_an_account_is_added_while_its_look_alike_is_still_returned(sync_service, engine, user_id, fake_provider):
    await _connect(sync_service, user_id, fake_provider, _v1(_account()))
    payload = {"accounts": _v1(_account())["accounts"] + _v2(_account())["accounts"]}

    await _sync(sync_service, engine, fake_provider, payload)

    assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com", "CON-9"]


async def test_a_look_alike_at_another_bank_is_added_once_described(sync_service, engine, user_id, fake_provider):
    await _connect(sync_service, user_id, fake_provider, _v1(_account()))
    await _sync(sync_service, engine, fake_provider, _v2(_account()))
    other = CONNECTION | {"org_id": "other.example", "org_url": "https://other.example"}

    await _sync(sync_service, engine, fake_provider, _v2(_account(), connections=[other]))

    assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com", "CON-9"]


async def test_a_held_account_does_not_keep_another_banks_vanished_pending(
    sync_service, engine, user_id, fake_provider
):
    other_org = {"domain": "other.example", "sfin-url": "https://bridge.example/s"}
    payload = _v1(_account())
    payload["accounts"].append(_account(pending=True) | {"org": other_org})
    await _connect(sync_service, user_id, fake_provider, payload)
    other = {"conn_id": "CON-2", "name": "Other", "org_id": "other.example"}

    response = _v2(_account(), connections=[other])
    response["accounts"].append(_account() | {"conn_id": "CON-2"})
    await _sync(sync_service, engine, fake_provider, response)

    assert _transaction_count(engine) == 6


async def test_an_account_is_added_before_waiting_longer_would_lose_transactions(
    sync_service, engine, user_id, fake_provider, monkeypatch
):
    """The bank posts one transaction a day, and the provider returns only those in the window asked for."""
    today = 0
    described: dict = {}

    async def fetch(self, start, end=None):
        days = [day for day in range(-90, today + 1) if start <= NOW + timedelta(days=day)]
        transactions = [
            {
                "id": f"D{day}",
                "posted": int((NOW + timedelta(days=day)).timestamp()),
                "amount": "-5",
                "description": "x",
            }
            for day in days
        ]
        account = _account() | {"transactions": transactions, "balance-date": int(NOW.timestamp())}
        return parse_account_set(_v2(account, **described) if today else _v1(account))

    async def sync_on(day: int) -> None:
        nonlocal today
        today = day
        await sync_service.sync_link(_link_id(engine))

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW + timedelta(days=today))
    await sync_service.connect(user_id, "fake", "token")

    for day in range(5, 76, 5):
        await sync_on(day)
        assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com"]
    for day in range(80, 151, 5):
        await sync_on(day)
        assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com", "CON-9"]
    described = GOOD
    await sync_on(155)

    with Session(engine) as session:
        stored = set(session.scalars(select(Transaction.external_id)))
    assert stored == {f"D{day}" for day in range(-90, 156)}
    assert _stored_link(engine).sync_issues == []


@pytest.mark.parametrize("described_after", [None, 5, 50])
@pytest.mark.parametrize("outage", ["missing", "named", "named, balance current", "general notice"])
@pytest.mark.parametrize("outage_days", [20, 60])
async def test_an_outage_before_the_move_counts_towards_the_wait(
    sync_service, engine, user_id, fake_provider, monkeypatch, outage_days, outage, described_after
):
    """The link keeps syncing thanks to another bank, while this one posts one transaction a day that isn't returned."""
    today = 0
    good_from = None if described_after is None else outage_days + described_after
    other = _account("B1") | {"org": {"domain": "other.example", "sfin-url": "https://bridge.example/s"}}

    def day_time(day: int) -> int:
        return int((NOW + timedelta(days=day)).timestamp())

    async def fetch(self, start, end=None):
        broken = 0 < today <= outage_days
        days = [day for day in range(-90, (0 if broken else today) + 1) if start <= NOW + timedelta(days=day)]
        account = _account() | {
            "balance-date": day_time(0 if broken and outage != "named, balance current" else today),
            "transactions": [
                {"id": f"D{day}", "posted": day_time(day), "amount": "-5", "description": "x"} for day in days
            ],
        }
        if today > outage_days:
            payload = _v2(account, **(GOOD if good_from is not None and today >= good_from else {}))
            payload["accounts"].append(other)
            return parse_account_set(payload)
        if broken and outage == "missing":
            return parse_account_set(_v1() | {"accounts": [other]})
        payload = _v1(account)
        payload["accounts"].append(other)
        if broken and outage == "general notice":
            payload["errors"] = ["A bank may need attention."]
        result = parse_account_set(payload)
        if broken and outage.startswith("named"):
            problem = FetchIssue(code="con.auth", message="Sign in again.", connection_id="bank.com")
            result = replace(result, issues=[problem])
        return result

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW + timedelta(days=today))
    await sync_service.connect(user_id, "fake", "token")
    for day in range(5, outage_days + 121, 5):
        today = day
        await sync_service.sync_link(_link_id(engine))
        if outage_days < day < 76 and (good_from is None or day < good_from):
            assert "CON-9" not in [connection for connection, _, _ in _accounts(engine)]

    with Session(engine) as session:
        stored = set(session.scalars(select(Transaction.external_id).where(Transaction.external_id.startswith("D"))))
    assert stored == {f"D{day}" for day in range(-90, today + 1)}


async def test_history_missed_before_a_hold_is_still_looked_for_after_it(
    sync_service, engine, user_id, fake_provider, monkeypatch
):
    healthy = parse_account_set(_v1(_account()))
    problem = FetchIssue(code="con.auth", message="Sign in again.", connection_id="bank.com")
    fake_provider.result = replace(healthy, issues=[problem])
    await sync_service.connect(user_id, "fake", "token")
    assert _stored_link(engine).history_incomplete

    # The longer fetch succeeds, but the held account isn't stored, so what it missed is still missing.
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW + timedelta(days=1))
    await _sync(sync_service, engine, fake_provider, _v2(_account()))
    assert _accounts(engine) == [("bank.com", "A1", 100)]
    fake_provider.fetch_starts.clear()

    # The server goes back to v1, so the account isn't new and only gets its history because it was missed.
    now = NOW + timedelta(days=2)
    monkeypatch.setattr(sync_module, "utcnow", lambda: now)
    fake_provider.result = healthy
    await sync_service.sync_link(_link_id(engine))

    assert fake_provider.fetch_starts[-1] == now - timedelta(days=90)
    assert not _stored_link(engine).history_incomplete


@pytest.mark.parametrize("failures", [0, 1])
@pytest.mark.parametrize("held_days", [5, 20, 40, 70])
async def test_nothing_is_lost_if_the_server_goes_back_to_v1_after_a_hold(
    sync_service, engine, user_id, fake_provider, monkeypatch, held_days, failures
):
    """The bank posts one transaction a day, which may only show up 10 days later."""
    today = 0
    starts: list[datetime] = []

    async def fetch(self, start, end=None):
        nonlocal failures
        now = NOW + timedelta(days=today)
        starts.append(start)
        if today > held_days and start == now - timedelta(days=90) and failures:
            failures -= 1
            raise ProviderError("Too long.")
        days = [day for day in range(-90, today - 9) if start <= NOW + timedelta(days=day)]
        transactions = [
            {
                "id": f"D{day}",
                "posted": int((NOW + timedelta(days=day)).timestamp()),
                "amount": "-5",
                "description": "x",
            }
            for day in days
        ]
        # A malformed record that only a longer fetch reaches must not cause one at every sync.
        if start < NOW - timedelta(days=50):
            transactions.append({"id": "BAD"})
        account = _account() | {"transactions": transactions, "balance-date": int(now.timestamp())}
        return parse_account_set(_v2(account) if 0 < today <= held_days else _v1(account))

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW + timedelta(days=today))
    await sync_service.connect(user_id, "fake", "token")
    for today in range(5, held_days + 1, 5):  # noqa: B007
        await sync_service.sync_link(_link_id(engine))
    failed = failures
    for today in range(held_days + 1, held_days + 4 + failed):  # noqa: B007
        starts.clear()
        await sync_service.sync_link(_link_id(engine))
        assert len(starts) == (2 if today <= held_days + 1 + failed else 1)
        if failures == 0 and failed and today == held_days + 1:
            assert any("not fetched: Too long." in issue for issue in _stored_link(engine).sync_issues)

    assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com"]
    with Session(engine) as session:
        stored = set(session.scalars(select(Transaction.external_id)))
    assert stored == {f"D{day}" for day in range(-90, today - 9)}
    assert _stored_link(engine).sync_issues == []


@pytest.mark.parametrize(("before", "after"), [(0, 0), (0, 1_790_000_000), (1_700_000_000, 1_700_000_000)])
async def test_an_account_whose_balance_date_is_unknown_or_old_is_held_too(
    sync_service, engine, user_id, fake_provider, before, after
):
    await _connect(sync_service, user_id, fake_provider, _v1(_account() | {"balance-date": before}))

    await _sync(sync_service, engine, fake_provider, _v2(_account() | {"balance-date": after}))
    assert [connection for connection, _, _ in _accounts(engine)] == ["bank.com"]

    await _sync(sync_service, engine, fake_provider, _v2(_account() | {"balance-date": after}, **GOOD))
    assert [connection for connection, _, _ in _accounts(engine)] == ["CON-9"]
    assert _transaction_count(engine) == 3


async def test_holding_back_does_not_compare_every_account_with_every_other(
    sync_service, engine, user_id, fake_provider
):
    """The provider controls both lists, so work growing with their product could stall every user's sync."""
    await _connect(sync_service, user_id, fake_provider, _v1(*(_account(f"OLD-{n}") for n in range(100))))
    result = parse_account_set(_v2(*(_account(f"NEW-{n}") for n in range(100)), _account("OLD-7")))
    calls = Counter()

    def count(frame, event, arg):
        if event == "call" and frame.f_code.co_filename == sync_module.__file__:
            calls[frame.f_code.co_name] += 1

    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        sys.setprofile(count)
        try:
            kept = sync_module._hold_back_undescribed(session, link, result, NOW)
        finally:
            sys.setprofile(None)

    assert "OLD-7" not in {account.id for account in kept.accounts}
    assert len(kept.accounts) == 100
    assert calls["_hold_back_undescribed"] == 1
    assert sum(calls.values()) < 1000


@pytest.mark.parametrize(
    ("stored", "new", "moved", "kept"), [(20, 20, 20, 0), (21, 21, 0, 21), (1, 21, 0, 0), (21, 1, 0, 1)]
)
async def test_accounts_sharing_an_id_are_matched_only_up_to_a_limit(
    sync_service, engine, user_id, fake_provider, stored, new, moved, kept
):
    """Many connections can reuse one account id, which finding accounts by id alone doesn't protect from."""
    old = [_account() | {"org": {"domain": f"bank{n}.com", "sfin-url": "https://b.example/s"}} for n in range(stored)]
    await _connect(sync_service, user_id, fake_provider, {"accounts": old})
    connections = [
        {"conn_id": f"CON-{n}", "name": "Bank", "org_id": f"ORG-{n}", "org_url": f"https://bank{n}.com"}
        for n in range(new)
    ]
    accounts = [_account() | {"conn_id": f"CON-{n}"} for n in range(new)]
    described = parse_account_set({"accounts": accounts, "connections": connections})
    undescribed = parse_account_set({"accounts": accounts})

    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        moves = sync_module._moved_accounts(session, link.id, described)
        result = sync_module._hold_back_undescribed(session, link, undescribed, NOW).accounts

    assert {(connection.external_id, new_id) for connection, _, new_id in moves} == {
        (f"bank{n}.com", f"CON-{n}") for n in range(moved)
    }
    assert len(result) == kept


async def test_institutions_are_compared_once_per_pair_of_connections(
    sync_service, engine, user_id, fake_provider, monkeypatch
):
    """Their URLs come from the provider, so comparing them for every pair of accounts could stall every sync."""
    old = [
        _account(f"A{i}") | {"org": {"domain": f"bank{n}.com", "sfin-url": "https://b.example/s"}}
        for i in range(5)
        for n in range(4)
    ]
    await _connect(sync_service, user_id, fake_provider, {"accounts": old})
    connections = [
        {"conn_id": f"CON-{n}", "name": "Bank", "org_id": f"ORG-{n}", "org_url": f"https://bank{n}.com"}
        for n in range(4)
    ]
    accounts = [_account(f"A{i}") | {"conn_id": f"CON-{n}"} for i in range(5) for n in range(4)]
    result = parse_account_set({"accounts": accounts, "connections": connections})
    compared = Counter()
    same_institution = sync_module._same_institution

    def count(old, new):
        compared[old.external_id, new.id] += 1
        return same_institution(old, new)

    monkeypatch.setattr(sync_module, "_same_institution", count)
    with Session(engine) as session:
        moves = sync_module._moved_accounts(session, _link_id(engine), result)

    assert len(moves) == 20
    assert len(compared) == 16
    assert set(compared.values()) == {1}


@pytest.mark.parametrize(("length", "host"), [(2048, "bank.com"), (2049, None)])
def test_an_oversized_url_names_no_host(length, host):
    """Cut short instead, it could match another bank's."""
    assert sync_module._host("https://bank.com/".ljust(length, "x")) == host


async def test_stored_transactions_are_read_once_per_renamed_account(sync_service, engine, user_id, fake_provider):
    await _connect(sync_service, user_id, fake_provider, _v1(_account("A1"), _account("A2")))
    connections = [CONNECTION | {"conn_id": f"CON-{n}"} for n in range(3)]
    accounts = [
        _account(account_id) | {"conn_id": f"CON-{n}", "name": "Renamed"}
        for account_id in ("A1", "A2")
        for n in range(3)
    ]
    result = parse_account_set({"accounts": accounts, "connections": connections})
    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM transactions" in statement:
            queries.append(parameters)

    with Session(engine) as session:
        link_id = _link_id(engine)
        event.listen(engine, "before_cursor_execute", record)
        try:
            sync_module._moved_accounts(session, link_id, result)
        finally:
            event.remove(engine, "before_cursor_execute", record)

    assert len(queries) == 2
