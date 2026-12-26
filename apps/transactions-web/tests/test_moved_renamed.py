"""An account renamed while its bank's connection id changed is recognised by its transactions."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchResult
from transactions_core import models as core
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


@pytest.fixture
def answers(monkeypatch, fake_provider) -> dict[str, FetchResult]:
    """What each token gets; one without an answer was revoked."""
    answers: dict[str, FetchResult] = {}

    async def fetch(self, start, end=None):
        if (answer := answers.get(self.credentials["token"])) is None:
            raise AuthenticationError("Access was revoked.")
        return answer

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    return answers


@pytest.fixture
def transactions(make_transaction) -> list[core.Transaction]:
    return [
        make_transaction("T1", NOW - timedelta(days=2), amount="-20.00"),
        make_transaction("T2", NOW - timedelta(days=40), amount="-7.00"),
        make_transaction("T3", NOW - timedelta(days=20), amount="-8.00"),
        make_transaction("T4", NOW - timedelta(days=60), amount="-9.00"),
    ]


@pytest.fixture
def at(make_result):
    """One account at the bank, under the given connection id."""

    def build(connection_id: str, name: str, transactions: list[core.Transaction]) -> FetchResult:
        result = make_result([replace(transaction, connection_id=connection_id) for transaction in transactions])
        return replace(
            result,
            connections=[core.Connection(id=connection_id, name="Big Bank", institution_id="BANK")],
            accounts=[replace(result.accounts[0], connection_id=connection_id, name=name)],
        )

    return build


def _stored(engine) -> list[tuple[str, str, int]]:
    """Every account's (connection id, name, number of transactions)."""
    with Session(engine) as session:
        accounts = session.execute(
            select(Connection.external_id, Account.name, Account.id).join(
                Account, Account.connection_id == Connection.id
            )
        ).all()
        return sorted(
            (connection, name, len(session.scalars(select(Transaction).where(Transaction.account_id == row_id)).all()))
            for connection, name, row_id in accounts
        )


async def test_reconnecting_continues_a_link_whose_only_account_was_also_renamed(
    sync_service, engine, user_id, answers, at, transactions
):
    answers["first"] = at("BANK", "Chequing", transactions)
    await sync_service.connect(user_id, "fake", "first")
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()

    del answers["first"]
    answers["second"] = at("CON-NEW", "Everyday", transactions[:3])
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("CON-NEW", "Everyday", 4)]
    with Session(engine) as session:
        assert session.scalars(select(Link.id)).all() == [link_id]


async def test_reconnecting_leaves_no_old_copy_of_a_renamed_account(
    sync_service, engine, user_id, answers, at, transactions
):
    def bank(connection_id: str, name: str) -> FetchResult:
        result = at(connection_id, name, transactions)
        savings = replace(result.accounts[0], id="ACT-2", name="Savings")
        return replace(result, accounts=[*result.accounts, savings])

    answers["first"] = bank("BANK", "Chequing")
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    answers["second"] = bank("CON-NEW", "Everyday")
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("CON-NEW", "Everyday", 4), ("CON-NEW", "Savings", 0)]


async def test_a_sync_follows_a_renamed_account(sync_service, engine, user_id, answers, at, transactions):
    answers["first"] = at("BANK", "Chequing", transactions)
    await sync_service.connect(user_id, "fake", "first")
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()

    answers["first"] = at("CON-NEW", "Everyday", transactions)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "Everyday", 4)]


@pytest.mark.parametrize("difference", ["none shared", "too few", "one date", "amount", "date", "pending", "undated"])
async def test_a_renamed_account_stays_apart_unless_its_transactions_agree(
    sync_service, engine, user_id, answers, at, transactions, difference
):
    first, *rest = transactions
    fields: dict[str, dict[str, object]] = {
        "pending": {"pending": True},
        "undated": {"posted_at": None},
    }
    before = [replace(transaction, **fields.get(difference, {})) for transaction in transactions]
    if difference == "one date":  # At different times.
        before = [replace(transaction, posted_at=NOW - timedelta(minutes=n)) for n, transaction in enumerate(before)]
    after = {
        "none shared": [replace(transaction, id=f"N-{transaction.id}") for transaction in transactions],
        "too few": transactions[:2],
        "amount": [replace(first, amount=Decimal("-3.00")), *rest],
        "date": [replace(first, posted_at=NOW), *rest],
    }.get(difference, before)
    answers["first"] = at("BANK", "Chequing", before)
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    answers["second"] = at("CON-NEW", "Everyday", after)
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("BANK", "Chequing", len(before)), ("CON-NEW", "Everyday", len(after))]


@pytest.mark.parametrize("shared", [1, 3])
@pytest.mark.parametrize("sparse", [None, "old", "new"])
async def test_transactions_in_common_by_coincidence_do_not_merge_two_accounts(
    sync_service, engine, user_id, answers, at, make_transaction, sparse, shared
):
    """Two logins at a bank can have accounts with the same id and fees with the same id, date and amount."""
    fees = [make_transaction(f"FEE{n}", NOW - timedelta(days=1 + 28 * n), amount="-5.00") for n in range(shared)]

    def history(prefix: str) -> list[core.Transaction]:
        return fees + [
            make_transaction(f"{prefix}{day}", NOW - timedelta(days=day), amount="-1.00") for day in range(1, 80)
        ]

    old = fees if sparse == "old" else history("S")
    new = fees if sparse == "new" else history("K")
    answers["first"] = at("BANK", "Sam", old)
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    answers["second"] = at("CON-NEW", "Kim", new)
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("BANK", "Sam", len(old)), ("CON-NEW", "Kim", len(new))]


async def test_what_only_one_side_covers_does_not_count_against_a_match(
    sync_service, engine, user_id, answers, at, make_transaction
):
    """The old link has older transactions, the new one those posted since access was revoked."""
    history = [make_transaction(f"T{day}", NOW - timedelta(days=day), amount="-1.00") for day in range(1, 61)]
    answers["first"] = at("BANK", "Chequing", history[25:])
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    answers["second"] = at("CON-NEW", "Everyday", history[:30])
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("CON-NEW", "Everyday", 60)]


async def test_nothing_moves_if_two_renamed_accounts_match(sync_service, engine, user_id, answers, at, transactions):
    answers["first"] = at("BANK", "Chequing", transactions)
    await sync_service.connect(user_id, "fake", "first")
    del answers["first"]
    sam, kim = at("CON-SAM", "Everyday", transactions), at("CON-KIM", "Joint", transactions)
    answers["second"] = replace(
        sam,
        connections=[*sam.connections, *kim.connections],
        accounts=[*sam.accounts, *kim.accounts],
        transactions=[*sam.transactions, *kim.transactions],
    )
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("BANK", "Chequing", 4), ("CON-KIM", "Joint", 4), ("CON-SAM", "Everyday", 4)]


async def test_an_account_with_the_same_name_wins_over_a_renamed_one(
    sync_service, engine, user_id, answers, at, transactions
):
    """Two logins can reach one joint account, each under its own name."""
    answers["first"] = at("BANK", "Chequing", transactions)
    await sync_service.connect(user_id, "fake", "first")
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()

    sam, kim = at("CON-SAM", "Chequing", transactions), at("CON-KIM", "Joint", transactions)
    answers["first"] = replace(
        sam,
        connections=[*sam.connections, *kim.connections],
        accounts=[*kim.accounts, *sam.accounts],
        transactions=[*sam.transactions, *kim.transactions],
    )
    with Session(engine) as session:
        account_id = session.scalars(select(Account.id)).one()
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-KIM", "Joint", 4), ("CON-SAM", "Chequing", 4)]
    with Session(engine) as session:
        assert session.get_one(Account, account_id).name == "Chequing"
