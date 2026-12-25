"""Accounts that come back under new connection ids: end to end through SimpleFIN v1 then v2, and the failure paths."""

import base64
import socket
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from transactions_core import FetchIssue, FetchResult, ProviderUnavailableError
from transactions_core import models as core
from transactions_core.providers.simplefin import provider as simplefin
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction, User

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
MONTH = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC), ZoneInfo("UTC"))
CLAIM_URL = "https://bridge.example/claim/abc"


class Clock:
    value = NOW


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> type[Clock]:
    Clock.value = NOW
    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


def _rows(engine) -> dict[str, tuple[int, str, list[str]]]:
    """Per account id and name: its row id, connection id and transaction ids. Fails on a duplicate."""
    with Session(engine) as session:
        rows = session.execute(select(Account, Connection.external_id).join(Connection)).all()
        found = {}
        for account, connection_id in rows:
            key = f"{account.external_id} {account.name}"
            assert key not in found, f"{key} is stored twice"
            ids = session.scalars(select(Transaction.external_id).where(Transaction.account_id == account.id))
            found[key] = (account.id, connection_id, sorted(ids))
        return found


def _everything(engine) -> list[tuple]:
    """Every stored connection, account and transaction, to compare before and after."""
    with Session(engine) as session:
        return [
            tuple(row)
            for table in (Connection.__table__, Account.__table__, Transaction.__table__)
            for row in session.execute(select(table).order_by(table.c.id))
        ]


def _connections(engine) -> set[str]:
    with Session(engine) as session:
        return set(session.scalars(select(Connection.external_id)))


def _shown(engine, user_id) -> list[str]:
    with Session(engine) as session:
        page = queries.transaction_page(session, session.get_one(User, user_id))
        return sorted(row.transaction.external_id for row in page.rows)


def _spent(engine, user_id) -> dict[str, dict[str, Decimal]]:
    with Session(engine) as session:
        return queries.spent_by_month(session, user_id, *MONTH)


def _hide(engine, model, external_id: str) -> None:
    with Session(engine) as session:
        session.scalars(select(model).where(model.external_id == external_id)).one().hidden = True
        session.commit()


# Through the real SimpleFIN provider


def _transaction(external_id: str, days_ago: int, amount: str, pending: bool = False) -> dict:
    when = int((NOW - timedelta(days=days_ago)).timestamp())
    dates = {"posted": 0, "transacted_at": when, "pending": True} if pending else {"posted": when}
    return {"id": external_id, "amount": amount, "description": external_id, **dates}


def _account(external_id: str, name: str, *transactions: dict) -> dict:
    return {
        "id": external_id,
        "name": name,
        "currency": "CAD",
        "balance": "100.00",
        "balance-date": int(NOW.timestamp()),
        "transactions": list(transactions),
    }


def _v1(accounts: list[dict]) -> dict:
    org = {"domain": "bigbank.example", "sfin-url": "https://bridge.example/simplefin", "name": "Big Bank"}
    return {"errors": [], "accounts": [{**account, "org": org} for account in accounts]}


def _v2(connections: dict[str, list[dict]]) -> dict:
    return {
        "errlist": [],
        "connections": [
            {
                "conn_id": key,
                "name": f"Big Bank {key}",
                "org_id": "ORG-1",
                "org_url": "bigbank.example",
                "sfin_url": "https://bridge.example/simplefin",
            }
            for key in connections
        ],
        "accounts": [{**account, "conn_id": key} for key, accounts in connections.items() for account in accounts],
    }


@pytest.fixture
def bridge(monkeypatch):
    """A fake SimpleFIN server; set the ``/accounts`` answer with ``bridge(payload)``.

    Like a real one, it leaves out transactions dated outside the requested range.
    """
    address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))  # respx intercepts every request.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [address])

    async def no_wait(seconds: float) -> None:
        pass

    monkeypatch.setattr(simplefin, "_sleep", no_wait)
    with respx.mock(assert_all_called=False) as router:
        router.post(CLAIM_URL).respond(text="https://user:password@bridge.example/simplefin")
        route = router.get(url__startswith="https://bridge.example/simplefin/accounts")

        def answer(payload: dict | None) -> None:
            def respond(request: httpx.Request) -> httpx.Response:
                if payload is None:
                    return httpx.Response(503)
                start, end = (int(request.url.params[name]) for name in ("start-date", "end-date"))
                accounts = [
                    {
                        **account,
                        "transactions": [
                            row
                            for row in account["transactions"]
                            if start <= (row["posted"] or row["transacted_at"]) < end
                        ],
                    }
                    for account in payload["accounts"]
                ]
                return httpx.Response(200, json={**payload, "accounts": accounts})

            route.mock(side_effect=respond)

        yield answer


CHEQUING = ("ACT-1", "Chequing")
SAVINGS = ("ACT-2", "Savings")


async def _connect_v1(service, engine, user_id, bridge) -> int:
    bridge(
        _v1(
            [
                _account(
                    *CHEQUING,
                    _transaction("OLD", 80, "-5.00"),
                    _transaction("NEW", 2, "-20.00"),
                    _transaction("GONE", 1, "-7.00", pending=True),
                    _transaction("STILL", 1, "-3.00", pending=True),
                ),
                _account(*SAVINGS, _transaction("FEE", 3, "-1.00")),
            ]
        )
    )
    await service.connect(user_id, "simplefin", base64.b64encode(CLAIM_URL.encode()).decode())
    assert _connections(engine) == {"bigbank.example"}
    with Session(engine) as session:
        return session.scalars(select(Link.id)).one()


V2_CHEQUING = _account(*CHEQUING, _transaction("NEW", 2, "-20.00"), _transaction("STILL", 1, "-3.00", pending=True))
V2_SAVINGS = _account(*SAVINGS, _transaction("FEE", 3, "-1.00"))


@pytest.mark.parametrize("split", [False, True])
async def test_a_server_moving_from_v1_to_v2_changes_nothing_but_the_connection(
    sync_service, engine, user_id, bridge, clock, split
):
    link_id = await _connect_v1(sync_service, engine, user_id, bridge)
    before = _rows(engine)
    assert _spent(engine, user_id) == {"October 2026": {"CAD": Decimal("21.00")}}  # Pending ones don't count.

    clock.value = NOW + timedelta(hours=6)
    bridge(_v2({"CON-A": [V2_CHEQUING], "CON-B": [V2_SAVINGS]} if split else {"CON-A": [V2_CHEQUING, V2_SAVINGS]}))
    await sync_service.sync_link(link_id)

    after = _rows(engine)
    assert after == {
        "ACT-1 Chequing": (before["ACT-1 Chequing"][0], "CON-A", ["NEW", "OLD", "STILL"]),
        "ACT-2 Savings": (before["ACT-2 Savings"][0], "CON-B" if split else "CON-A", ["FEE"]),
    }
    assert _connections(engine) == ({"CON-A", "CON-B"} if split else {"CON-A"})
    assert _spent(engine, user_id) == {"October 2026": {"CAD": Decimal("21.00")}}

    stored = _everything(engine)
    for hours in (12, 18):
        clock.value = NOW + timedelta(hours=hours)
        await sync_service.sync_link(link_id)
        assert _everything(engine) == stored


@pytest.mark.parametrize(("model", "external_id"), [(Connection, "bigbank.example"), (Account, "ACT-1")])
async def test_hidden_data_stays_off_the_dashboard_after_v2(
    sync_service, engine, user_id, bridge, clock, model, external_id
):
    link_id = await _connect_v1(sync_service, engine, user_id, bridge)
    _hide(engine, model, external_id)
    shown = _shown(engine, user_id)
    assert shown == ([] if model is Connection else ["FEE"])

    for hours in (6, 12):
        clock.value = NOW + timedelta(hours=hours)
        bridge(_v2({"CON-A": [V2_CHEQUING], "CON-B": [V2_SAVINGS]}))
        await sync_service.sync_link(link_id)
        assert _shown(engine, user_id) == shown


async def test_what_a_bank_posted_while_broken_arrives_when_it_returns_under_v2(
    sync_service, engine, user_id, bridge, clock
):
    """A v1 error does not say which bank it is about, so nothing else tells that history was missed."""
    old = _transaction("OLD", 2, "-5.00")
    broken = {**_v1([_account(*CHEQUING, old)]), "errors": ["A bank needs your attention."]}
    bridge(broken)
    await sync_service.connect(user_id, "simplefin", base64.b64encode(CLAIM_URL.encode()).decode())
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    for day in range(1, 40):
        clock.value = NOW + timedelta(days=day)
        await sync_service.sync_link(link_id)

    clock.value = NOW + timedelta(days=40)
    missed = [_transaction(f"DAY-{day}", -day, "-1.00") for day in (4, 12, 39)]
    bridge(_v2({"CON-A": [_account(*CHEQUING, old, *missed)]}))
    await sync_service.sync_link(link_id)

    _, connection_id, ids = _rows(engine)["ACT-1 Chequing"]
    assert (connection_id, ids) == ("CON-A", ["DAY-12", "DAY-39", "DAY-4", "OLD"])


async def test_an_outage_before_v2_loses_nothing_and_the_move_still_happens(
    sync_service, engine, user_id, bridge, clock
):
    link_id = await _connect_v1(sync_service, engine, user_id, bridge)
    before = _everything(engine)

    clock.value = NOW + timedelta(hours=6)
    bridge(None)
    await sync_service.sync_link(link_id)
    assert _everything(engine) == before

    clock.value = NOW + timedelta(hours=12)
    bridge(_v2({"CON-A": [V2_CHEQUING, V2_SAVINGS]}))
    await sync_service.sync_link(link_id)
    assert _connections(engine) == {"CON-A"}
    assert _rows(engine)["ACT-1 Chequing"][2] == ["NEW", "OLD", "STILL"]


# Through the fake provider


@pytest.fixture
def before(make_result, make_transaction) -> FetchResult:
    result = make_result([make_transaction("T1", NOW - timedelta(days=2), amount="-20.00")])
    return replace(
        result,
        connections=[replace(result.connections[0], id="BANK", institution_id="BANK")],
        accounts=[replace(account, connection_id="BANK") for account in result.accounts],
        transactions=[replace(transaction, connection_id="BANK") for transaction in result.transactions],
    )


def _under(result: FetchResult, connection_id: str) -> FetchResult:
    return replace(
        result,
        connections=[core.Connection(id=connection_id, name="Big Bank", institution_id="BANK")],
        accounts=[replace(account, connection_id=connection_id) for account in result.accounts],
        transactions=[replace(transaction, connection_id=connection_id) for transaction in result.transactions],
    )


async def _connect(service, engine, user_id) -> int:
    await service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        return session.scalars(select(Link.id).order_by(Link.id.desc())).first() or 0


async def test_a_move_whose_longer_fetch_fails_is_made_by_a_later_sync(
    sync_service, engine, user_id, fake_provider, before, clock, monkeypatch
):
    """A moved account's history is asked for again; nothing may be lost if that request fails."""
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    rows = _rows(engine)
    _hide(engine, Connection, "BANK")
    down = True
    failures = 0

    async def fetch(self, start, end=None):
        nonlocal failures
        if down and start <= clock.value - sync_module.INITIAL_HISTORY:
            failures += 1
            raise ProviderUnavailableError("Down.")
        return _under(before, "CON-NEW")

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    clock.value = NOW + timedelta(hours=6)
    await sync_service.sync_link(link_id)
    assert failures == 1
    assert _rows(engine) == rows  # Not moved yet, or its history would never be asked for again.
    assert _shown(engine, user_id) == []

    down = False
    clock.value = NOW + timedelta(hours=12)
    await sync_service.sync_link(link_id)
    row_id, _, ids = rows["ACT-1 Chequing"]
    assert _rows(engine) == {"ACT-1 Chequing": (row_id, "CON-NEW", ids)}
    assert _connections(engine) == {"CON-NEW"}
    assert _shown(engine, user_id) == []
    with Session(engine) as session:
        assert session.scalars(select(Connection.hidden)).one()
        assert not session.scalars(select(Account.hidden)).one()


async def test_an_error_while_storing_a_move_undoes_all_of_it(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    stored = _everything(engine)
    fake_provider.result = _under(before, "CON-NEW")

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(sync_module, "_upsert_transactions", fail)
        with suppress(RuntimeError):  # Whether it is raised or recorded on the link is not this test's concern.
            await sync_service.sync_link(link_id)
    assert _everything(engine) == stored

    await sync_service.sync_link(link_id)
    assert _connections(engine) == {"CON-NEW"}


async def test_a_link_disconnected_during_a_move_leaves_nothing_behind(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)

    async def fetch_then_disconnect(self, start, end=None):
        with Session(engine) as session:
            if link := session.get(Link, link_id):
                session.delete(link)
                session.commit()
        return _under(before, "CON-NEW")

    monkeypatch.setattr(fake_provider, "fetch", fetch_then_disconnect)
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        for model in (Link, Connection, Account, Transaction):
            assert session.scalar(select(func.count()).select_from(model)) == 0


async def test_other_links_and_users_with_the_same_ids_are_untouched(
    sync_service, engine, user_id, fake_provider, before
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        other = User(username="bob", password_hash="unused")
        session.add(other)
        session.commit()
        bob = other.id
    await _connect(sync_service, engine, user_id)
    await _connect(sync_service, engine, bob)

    def others() -> list[tuple]:
        with Session(engine) as session:
            rows = session.execute(
                select(Connection.link_id, Connection.id, Connection.external_id, Account.id, Transaction.id)
                .join(Account, Account.connection_id == Connection.id)
                .join(Transaction, Transaction.account_id == Account.id)
                .where(Connection.link_id != link_id)
                .order_by(Transaction.id)
            )
            return [tuple(row) for row in rows]

    untouched = others()
    assert len(untouched) == 2
    fake_provider.result = _under(before, "CON-NEW")
    await sync_service.sync_link(link_id)

    assert others() == untouched
    with Session(engine) as session:
        moved = session.scalars(select(Connection.external_id).where(Connection.link_id == link_id)).all()
        assert moved == ["CON-NEW"]


@pytest.mark.parametrize("reason", ["account under it", "two old candidates", "issue only"])
async def test_an_unclear_move_keeps_the_old_account_and_its_history(
    sync_service, engine, user_id, fake_provider, before, reason
):
    account = before.accounts[0]
    if reason == "two old candidates":
        twin = replace(account, connection_id="bank.example")
        fake_provider.result = replace(
            before,
            connections=[
                *before.connections,
                core.Connection(id="bank.example", name="Other", institution_id="bank.example"),
            ],
            accounts=[account, twin],
        )
    else:
        fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        old = session.execute(select(Account.id, Account.connection_id).order_by(Account.id)).all()

    after = _under(before, "CON-NEW")
    if reason == "two old candidates":  # One matches by institution id, the other by host.
        after = replace(after, connections=[replace(after.connections[0], institution_url="https://bank.example")])
    elif reason == "account under it":  # Not described among the connections, but still in use.
        after = replace(after, accounts=[*after.accounts, replace(account, id="ACT-9", name="Loan")])
    elif reason == "issue only":
        issue = FetchIssue("con.auth", "Sign in again.", connection_id="BANK")
        after = replace(after, issues=[issue])
    fake_provider.result = after
    for _ in range(2):
        await sync_service.sync_link(link_id)

    with Session(engine) as session:
        kept = select(Account.id, Account.connection_id).where(Account.id.in_([row.id for row in old]))
        assert session.execute(kept.order_by(Account.id)).all() == old
        new = select(func.count()).select_from(Account).join(Connection).where(Connection.external_id == "CON-NEW")
        assert session.scalar(new) == 1
        history = select(Transaction.external_id).where(Transaction.account_id == old[0].id)
        assert session.scalars(history).all() == ["T1"]
