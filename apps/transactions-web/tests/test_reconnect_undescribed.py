"""Reconnecting while a server that moved to SimpleFIN v2 doesn't describe a bank yet.

The links are merged because of another account they share, so the bank's accounts are stored under both ids. They are
joined once the bank is described.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchResult
from transactions_core import models as core
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction, User

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
SHARED = core.Connection(id="CON-S", name="Shared Bank", institution_id="SHARED")
OLD = core.Connection(id="BANK", name="Big Bank", institution_id="BANK")
NEW = core.Connection(id="CON-NEW", name="Big Bank - Sam", institution_id="BANK")
DAYS = {"T1": 2, "T2": 20, "T3": 40, "T4": 60}

type Build = Callable[..., FetchResult]


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


@pytest.fixture
def answers(monkeypatch, fake_provider) -> dict[str, FetchResult]:
    """What each token gets; one without an answer was revoked."""
    answers: dict[str, FetchResult] = {}

    async def fetch(self, start, end=None):
        if (answer := answers.get(self.credentials["token"])) is None:
            raise AuthenticationError("Access was revoked.")
        return replace(answer, transactions=[t for t in answer.transactions if (t.posted_at or NOW) >= start])

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    return answers


@pytest.fixture
def build(make_result, make_transaction) -> Build:
    """The shared account, and ACT-1 at the bank under ``connection_id`` with a transaction per id in ``days``."""

    def build(connection_id: str, *described: core.Connection, days: dict[str, int] = DAYS, **changes) -> FetchResult:
        transactions = [
            replace(make_transaction(key, NOW - timedelta(days=day), amount="-5.00"), connection_id=connection_id)
            for key, day in days.items()
        ]
        result = make_result(transactions)
        account = replace(result.accounts[0], connection_id=connection_id)
        shared = replace(account, id="ACT-S", connection_id="CON-S", name="Visa")
        return replace(
            result,
            connections=[SHARED, *described],
            accounts=[shared, account],
            transactions=[replace(transaction, **changes) for transaction in transactions],
        )

    return build


def _stored(engine) -> dict[tuple[str, str], list[str]]:
    """The transaction ids of each (connection id, account id)."""
    with Session(engine) as session:
        rows = session.execute(
            select(Connection.external_id, Account.external_id, Account.id).join(
                Account, Account.connection_id == Connection.id
            )
        ).all()
        return {
            (connection, account): sorted(
                session.scalars(select(Transaction.external_id).where(Transaction.account_id == row_id))
            )
            for connection, account, row_id in rows
        }


def _shown(engine, user_id) -> list[str]:
    with Session(engine) as session:
        page = queries.transaction_page(session, session.get_one(User, user_id))
        return sorted(row.transaction.external_id for row in page.rows)


async def _reconnect(service, user_id, answers, first: FetchResult, second: FetchResult) -> None:
    answers["first"] = first
    await service.connect(user_id, "fake", "first")
    del answers["first"]
    answers["second"] = second
    await service.connect(user_id, "fake", "second")


async def _sync(service, engine) -> None:
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()  # The links were merged.
    await service.sync_link(link_id)


async def test_a_bank_described_only_after_reconnecting_does_not_stay_twice(
    sync_service, engine, user_id, answers, build
):
    recent = {key: DAYS[key] for key in ("T1", "T2", "T3")} | {"GAP": 1}
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), build("CON-NEW", days=recent))

    answers["second"] = build("CON-NEW", NEW, days=recent)
    await _sync(sync_service, engine)

    assert _stored(engine) == {("CON-S", "ACT-S"): [], ("CON-NEW", "ACT-1"): ["GAP", "T1", "T2", "T3", "T4"]}
    assert _shown(engine, user_id) == ["GAP", "T1", "T2", "T3", "T4"]


async def test_a_third_token_joins_the_copies_too(sync_service, engine, user_id, answers, build):
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), build("CON-NEW"))
    del answers["second"]
    answers["third"] = build("CON-NEW", NEW)
    await sync_service.connect(user_id, "fake", "third")

    assert _stored(engine) == {("CON-S", "ACT-S"): [], ("CON-NEW", "ACT-1"): sorted(DAYS)}


@pytest.mark.parametrize("hidden_level", [Connection, Account])
@pytest.mark.parametrize("hidden_copy", ["BANK", "CON-NEW", "both"])
async def test_joining_shows_what_either_copy_showed(
    sync_service, engine, user_id, answers, build, hidden_level, hidden_copy
):
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), build("CON-NEW"))
    with Session(engine) as session:
        for connection_id in ["BANK", "CON-NEW"] if hidden_copy == "both" else [hidden_copy]:
            connection = session.scalars(select(Connection).where(Connection.external_id == connection_id)).one()
            account = session.scalars(select(Account).where(Account.connection_id == connection.id)).one()
            (connection if hidden_level is Connection else account).hidden = True
        session.commit()

    answers["second"] = build("CON-NEW", NEW)
    await _sync(sync_service, engine)

    assert len(_stored(engine)) == 2
    assert _shown(engine, user_id) == ([] if hidden_copy == "both" else sorted(DAYS))


@pytest.mark.parametrize(
    "difference", ["amounts", "ids", "too few", "institution", "currency", "still returned", "described"]
)
async def test_copies_that_may_be_different_accounts_stay_apart(
    sync_service, engine, user_id, answers, build, difference
):
    changes: dict[str, object] = {"amount": 1} if difference == "amounts" else {}
    days = {"ids": {f"N-{key}": day for key, day in DAYS.items()}, "too few": {"T1": 2, "T2": 20}}.get(difference, DAYS)
    unrelated = replace(NEW, institution_id="OTHER")
    before = [unrelated] if difference == "described" else []
    await _reconnect(
        sync_service, user_id, answers, build("BANK", OLD), build("CON-NEW", *before, days=days, **changes)
    )
    stored = _stored(engine)
    assert len(stored) == 3
    if difference == "currency":
        with Session(engine) as session:
            for account in session.scalars(select(Account).join(Connection).where(Connection.external_id == "BANK")):
                account.currency = "USD"
            session.commit()

    described = {"institution": [unrelated], "still returned": [NEW, OLD]}.get(difference, [NEW])
    answers["second"] = build("CON-NEW", *described, days=days, **changes)
    await _sync(sync_service, engine)

    assert _stored(engine) == stored


async def test_nothing_is_joined_if_two_copies_match(sync_service, engine, user_id, answers, build):
    """A joint account that two logins reach."""

    def both(*described: core.Connection) -> FetchResult:
        sam, kim = build("CON-NEW", *described), build("CON-KIM")
        return replace(
            sam, accounts=[*sam.accounts, kim.accounts[1]], transactions=[*sam.transactions, *kim.transactions]
        )

    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), both())
    stored = _stored(engine)
    answers["second"] = both(NEW, replace(NEW, id="CON-KIM"))
    await _sync(sync_service, engine)

    assert len(stored) == 4
    assert _stored(engine) == stored


async def test_joining_keeps_when_an_undated_transaction_was_first_seen(
    sync_service, engine, user_id, answers, build, make_transaction, clock
):
    def with_undated(result: FetchResult) -> FetchResult:
        undated = replace(result.transactions[0], id="UNDATED", posted_at=None, pending=True)
        return replace(result, transactions=[*result.transactions, undated])

    answers["first"] = with_undated(build("BANK", OLD))
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    clock.value = NOW + timedelta(days=5)
    answers["second"] = with_undated(build("CON-NEW"))
    await sync_service.connect(user_id, "fake", "second")
    # Not refreshed by the sync that joins them.
    issue = core.FetchIssue("con.auth", "Sign in again.", connection_id="CON-NEW")
    answers["second"] = replace(build("CON-NEW", NEW), issues=[issue])
    await _sync(sync_service, engine)

    with Session(engine) as session:
        row = session.scalars(select(Transaction).where(Transaction.external_id == "UNDATED")).one()
        assert (row.first_seen_at, row.occurred_at) == (NOW, NOW)


async def test_a_pending_transaction_that_posted_meanwhile_is_not_left_behind(
    sync_service, engine, user_id, answers, build
):
    first = build("BANK", OLD)
    pending = replace(first.transactions[0], id="PENDING", pending=True)
    first = replace(first, transactions=[*first.transactions, pending])
    await _reconnect(sync_service, user_id, answers, first, build("CON-NEW"))
    assert _stored(engine)["BANK", "ACT-1"] == ["PENDING", *DAYS]

    answers["second"] = build("CON-NEW", NEW)
    await _sync(sync_service, engine)

    assert _stored(engine)["CON-NEW", "ACT-1"] == sorted(DAYS)


@pytest.mark.parametrize("third_token", [False, True])
async def test_a_transaction_that_only_the_old_copy_has_as_posted_is_kept(
    sync_service, engine, user_id, answers, build, clock, third_token
):
    """The server went back to v1 for a while, and the pending copy is too old to be fetched again."""
    days = DAYS | {"PX": 1}

    def with_pending(result: FetchResult) -> FetchResult:
        return replace(result, transactions=[replace(t, pending=t.id == "PX") for t in result.transactions])

    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), with_pending(build("CON-NEW", days=days)))
    answers["second"] = build("BANK", OLD, days=days)
    for later in (1, 200):
        clock.value = NOW + timedelta(days=later)
        await _sync(sync_service, engine)

    answers["second"] = build("CON-NEW", NEW, days=days)
    if third_token:
        answers["third"] = answers.pop("second")
        await sync_service.connect(user_id, "fake", "third")
    await _sync(sync_service, engine)

    assert _stored(engine) == {("CON-S", "ACT-S"): [], ("CON-NEW", "ACT-1"): sorted(days)}


async def test_what_the_describing_sync_fetches_counts_as_a_match(sync_service, engine, user_id, answers, build):
    few = {"T1": 2, "T2": 5}
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), build("CON-NEW", days=few))
    # The rest had not arrived under the new id before.
    first = {"T1": 2, "T2": 5, "T3": 8, "T4": 60}
    with Session(engine) as session:
        for row in session.scalars(
            select(Transaction).join(Account).join(Connection).where(Connection.external_id == "BANK")
        ):
            row.posted_at = row.occurred_at = NOW - timedelta(days=first[row.external_id])
        session.commit()

    answers["second"] = build("CON-NEW", NEW, days=few | {"T3": 8})
    await _sync(sync_service, engine)

    assert _stored(engine) == {("CON-S", "ACT-S"): [], ("CON-NEW", "ACT-1"): sorted(DAYS)}


def _connections(engine) -> dict[str, bool]:
    """Whether each stored connection is hidden."""
    with Session(engine) as session:
        return {row.external_id: row.hidden for row in session.scalars(select(Connection))}


@pytest.mark.parametrize("left", [False, True])
async def test_joining_one_account_leaves_the_others_as_they_were(sync_service, engine, user_id, answers, build, left):
    def plus(result: FetchResult, account_id: str) -> FetchResult:
        """With another account at the bank, which has one transaction."""
        account = replace(result.accounts[1], id=account_id)
        transaction = replace(result.transactions[0], id=f"T-{account_id}", account_id=account_id)
        return replace(result, accounts=[*result.accounts, account], transactions=[*result.transactions, transaction])

    first = plus(build("BANK", OLD), "ACT-OLD") if left else build("BANK", OLD)
    await _reconnect(sync_service, user_id, answers, first, plus(build("CON-NEW"), "ACT-NEW"))
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "CON-NEW")).one().hidden = True
        session.commit()
    shown = _shown(engine, user_id)

    answers["second"] = plus(build("CON-NEW", NEW), "ACT-NEW")
    await _sync(sync_service, engine)

    assert _shown(engine, user_id) == shown == sorted([*DAYS, *(["T-ACT-OLD"] if left else [])])
    assert _connections(engine) == {"CON-S": False, "CON-NEW": False} | ({"BANK": False} if left else {})
    assert _stored(engine) == {
        ("CON-S", "ACT-S"): [],
        ("CON-NEW", "ACT-1"): sorted(DAYS),
        ("CON-NEW", "ACT-NEW"): ["T-ACT-NEW"],
    } | ({("BANK", "ACT-OLD"): ["T-ACT-OLD"]} if left else {})


async def test_nothing_is_joined_if_two_old_copies_match_one(sync_service, engine, user_id, answers, build):
    other = replace(OLD, id="bank.example", institution_id="bank.example", institution_url="https://bank.example")
    one, two = build("BANK", OLD, other), build("bank.example")
    first = replace(one, accounts=[*one.accounts, two.accounts[1]], transactions=[*one.transactions, *two.transactions])
    await _reconnect(sync_service, user_id, answers, first, build("CON-NEW"))
    stored = _stored(engine)
    assert len(stored) == 4

    answers["second"] = build("CON-NEW", replace(NEW, institution_url="https://bank.example"))
    await _sync(sync_service, engine)

    assert _stored(engine) == stored


async def test_joining_keeps_the_newer_balance_and_the_first_date(sync_service, engine, user_id, answers, build, clock):
    """The server went back to v1 for a while, then describes the bank without returning its account."""

    def undated(result: FetchResult, *, pending: bool) -> FetchResult:
        extra = replace(result.transactions[0], id="UNDATED", posted_at=None, pending=pending)
        return replace(result, transactions=[*result.transactions, extra])

    second = undated(build("CON-NEW"), pending=True)
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), second)
    clock.value = NOW + timedelta(days=5)
    back = undated(build("BANK", OLD), pending=False)
    shared, account = back.accounts
    newer = replace(account, balance=Decimal("999"), balance_date=clock.value)
    answers["second"] = replace(back, accounts=[shared, newer])
    await _sync(sync_service, engine)

    issue = core.FetchIssue("con.auth", "Sign in again.", connection_id="CON-NEW")
    answers["second"] = replace(build("CON-NEW", NEW), accounts=[shared], transactions=[], issues=[issue])
    await _sync(sync_service, engine)

    assert _stored(engine) == {("CON-S", "ACT-S"): [], ("CON-NEW", "ACT-1"): [*DAYS, "UNDATED"]}
    with Session(engine) as session:
        row = session.scalars(select(Account).where(Account.external_id == "ACT-1")).one()
        assert (row.balance, row.balance_date) == (Decimal("999"), clock.value)
        transactions = {t.external_id: t for t in session.scalars(select(Transaction))}
        assert (transactions["UNDATED"].pending, transactions["UNDATED"].occurred_at) == (False, NOW)
        assert transactions["T4"].occurred_at == NOW - timedelta(days=60)  # By its own date, not when first seen.


async def test_pending_transactions_are_no_evidence(sync_service, engine, user_id, answers, build):
    second = build("CON-NEW")
    second = replace(second, transactions=[replace(t, pending=True) for t in second.transactions])
    await _reconnect(sync_service, user_id, answers, build("BANK", OLD), second)
    stored = _stored(engine)

    answers["second"] = replace(second, connections=[SHARED, NEW])
    await _sync(sync_service, engine)

    assert _stored(engine) == stored
