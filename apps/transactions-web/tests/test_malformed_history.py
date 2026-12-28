"""An account whose whole transaction list is malformed must get the history it missed, at a bounded request cost."""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchIssue, FetchResult
from transactions_core.providers.simplefin.parsing import parse_account_set
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction
from transactions_web.sync import INITIAL_HISTORY, OVERLAP

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
SYNCS_PER_DAY = 4


class Bank:
    """A SimpleFIN server whose accounts each post one transaction a day, at noon."""

    def __init__(self) -> None:
        self.now = NOW
        self.accounts = ["A1"]
        self.is_malformed: Callable[[str, bool], bool] = lambda account_id, longer: False
        """Whether an account's list is malformed, given its id and whether the request is for 90 days."""
        self.omits: Callable[[str, bool], bool] = lambda account_id, longer: False
        self.bad_record_on: int | None = None
        """The day of a single transaction that is malformed."""
        self.pending: dict[str, int] = {}
        """The day of each account's pending transaction."""
        self.issues: list[FetchIssue] = []
        self.requests: list[bool] = []
        """Whether each request was for 90 days."""
        self.reach = NOW
        """How far back the last request for 90 days went."""
        self.revoked: set[str] = set()
        self.is_v1 = False
        self.is_described = True
        """Whether v2 responses describe the connection."""

    @property
    def today(self) -> int:
        return (self.now - NOW).days

    def fetch(self, start: datetime, end: datetime) -> FetchResult:
        longer = end - start >= INITIAL_HISTORY
        self.requests.append(longer)
        if longer:
            self.reach = start
        accounts = [
            {
                "id": account_id,
                **({"org": {"domain": "bank.com"}} if self.is_v1 else {"conn_id": "CON-1"}),
                "name": account_id,
                "currency": "CAD",
                "balance": "100",
                "balance-date": int(end.timestamp()),
                "transactions": None if self.is_malformed(account_id, longer) else self._listed(account_id, start),
            }
            for account_id in self.accounts
            if not self.omits(account_id, longer)
        ]
        connection = {"conn_id": "CON-1", "name": "Bank", "org_id": "bank.com", "org_url": "https://bank.com"}
        connections = [connection] if self.is_described and not self.is_v1 else []
        result = parse_account_set({"connections": connections, "accounts": accounts})
        return replace(result, issues=[*result.issues, *self.issues])

    def _listed(self, account_id: str, start: datetime) -> list[dict]:
        listed = []
        for day in range(-90, self.today + 1):
            if (posted := NOW + timedelta(days=day)) >= start:
                record = {"id": f"{account_id}/{day}", "posted": int(posted.timestamp()), "amount": "-5"}
                listed.append(record if day == self.bad_record_on else record | {"description": "x"})
        if account_id in self.pending:
            date = int((NOW + timedelta(days=self.pending[account_id])).timestamp())
            listed.append({"id": "P", "posted": 0, "transacted_at": date, "amount": "-1", "description": "p"})
        return listed


@pytest.fixture
def bank(monkeypatch, fake_provider) -> Bank:
    bank = Bank()

    async def fetch(self, start, end=None):
        if self.credentials["token"] in bank.revoked:
            raise AuthenticationError("Access was revoked. Reconnect.")
        return bank.fetch(start, end or bank.now)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    monkeypatch.setattr(sync_module, "utcnow", lambda: bank.now)
    return bank


@pytest.fixture
def sync_days(sync_service, engine, bank) -> Callable:
    async def sync_days(days: float) -> list[bool]:
        """Sync as often as the background does. Returns the requests made."""
        with Session(engine) as session:
            link_id = session.scalars(select(Link.id)).one()
        bank.requests.clear()
        for _ in range(int(days * SYNCS_PER_DAY)):
            bank.now += timedelta(days=1) / SYNCS_PER_DAY
            await sync_service.sync_link(link_id)
        return list(bank.requests)

    return sync_days


def _missing(engine, bank: Bank, account_id: str = "A1") -> list[int]:
    """The days whose transaction is not stored, though the last request for 90 days could have had it."""
    with Session(engine) as session:
        stored = set(session.scalars(select(Transaction.external_id)))
    days = [day for day in range(-90, bank.today + 1) if NOW + timedelta(days=day) >= bank.reach]
    return [day for day in days if f"{account_id}/{day}" not in stored]


def _sync_issues(engine) -> list[str]:
    with Session(engine) as session:
        return session.scalars(select(Link)).one().sync_issues


async def test_healthy_syncs_make_one_request_each(sync_service, bank, user_id, sync_days):
    await sync_service.connect(user_id, "fake", "token")
    assert bank.requests == [True]
    assert await sync_days(3) == [False] * 12


@pytest.mark.parametrize("malformed_days", [0, 3])
async def test_history_missed_by_a_malformed_first_sync_is_fetched_once_the_list_is_readable(
    sync_service, engine, bank, user_id, sync_days, malformed_days
):
    bank.is_malformed = lambda account_id, longer: True
    await sync_service.connect(user_id, "fake", "token")
    # While it stays malformed, a longer request would be too.
    assert await sync_days(malformed_days) == [False] * SYNCS_PER_DAY * malformed_days

    bank.is_malformed = lambda account_id, longer: False
    assert await sync_days(2) == [False, True] + [False] * 7
    assert _missing(engine, bank) == []
    assert _sync_issues(engine) == []


async def test_it_is_fetched_even_if_an_old_pending_transaction_lengthens_the_usual_window(
    sync_service, engine, bank, user_id, sync_days
):
    bank.accounts = ["A1", "A2"]
    bank.pending = {"A2": -40}
    bank.is_malformed = lambda account_id, longer: account_id == "A1"
    await sync_service.connect(user_id, "fake", "token")

    bank.is_malformed = lambda account_id, longer: False
    await sync_days(0.25)
    assert _missing(engine, bank) == []


async def test_a_single_malformed_record_in_the_first_sync_costs_no_extra_request(
    sync_service, engine, bank, user_id, sync_days
):
    bank.bad_record_on = -60
    await sync_service.connect(user_id, "fake", "token")
    assert _missing(engine, bank) == [-60]
    assert await sync_days(3) == [False] * 12


@pytest.mark.parametrize("problem", ["is_malformed", "omits"])
@pytest.mark.parametrize("cause", ["first sync", "outage"])
async def test_an_account_unreadable_in_the_longer_request_is_tried_again_daily(
    sync_service, engine, bank, user_id, sync_days, cause, problem
):
    if cause == "outage":
        await sync_service.connect(user_id, "fake", "token")
        bank.issues = [FetchIssue("con.auth", "Sign in again", connection_id="CON-1")]
        bank.is_malformed = lambda account_id, longer: True
        await sync_days(30)
        bank.issues = []
    else:
        bank.is_malformed = lambda account_id, longer: True
        await sync_service.connect(user_id, "fake", "token")
    bank.is_malformed = lambda account_id, longer: False

    setattr(bank, problem, lambda account_id, longer: longer)
    requests = await sync_days(3)
    assert _missing(engine, bank) != []
    assert sum(requests) == 3

    setattr(bank, problem, lambda account_id, longer: False)
    requests = await sync_days(2)
    assert _missing(engine, bank) == []
    assert sum(requests) == 1
    assert _sync_issues(engine) == []


async def test_accounts_that_stay_unreadable_in_the_longer_request_are_given_up(
    sync_service, engine, bank, user_id, sync_days
):
    """They must not keep each other's tries going, nor stop a readable account from getting its history."""
    bank.accounts = ["A1", "A2", "A3"]
    bank.is_malformed = lambda account_id, longer: True
    await sync_service.connect(user_id, "fake", "token")

    bank.is_malformed = lambda account_id, longer: longer and account_id != "A3"
    requests = await sync_days(60)
    assert _missing(engine, bank, "A3") == []
    assert sum(requests) == 15  # One a day for two weeks, counting both ends.
    assert not any(requests[-40 * SYNCS_PER_DAY :])
    assert _sync_issues(engine) == []


async def test_a_list_only_malformed_in_the_longer_request_does_not_cause_more_of_them(
    sync_service, engine, bank, user_id, sync_days
):
    """Another account asked for it, and this one missed nothing."""
    bank.accounts = ["A1", "A2"]
    bank.is_malformed = lambda account_id, longer: account_id == "A1"
    await sync_service.connect(user_id, "fake", "token")

    bank.is_malformed = lambda account_id, longer: longer and account_id == "A2"
    assert sum(await sync_days(5)) == 1
    assert _missing(engine, bank) == _missing(engine, bank, "A2") == []


async def test_history_missed_by_a_malformed_first_sync_of_a_reconnected_link_is_fetched(
    sync_service, engine, bank, user_id, sync_days
):
    await sync_service.connect(user_id, "fake", "first")
    bank.revoked = {"first"}
    bank.now += timedelta(days=30)
    bank.accounts = ["A1", "A2"]
    bank.is_malformed = lambda account_id, longer: True
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        assert len(session.scalars(select(Link)).all()) == 1
        behind = {row.external_id: row.behind_since for row in session.scalars(select(Account))}
    assert behind == {"A1": NOW, "A2": bank.now - INITIAL_HISTORY + OVERLAP}

    bank.is_malformed = lambda account_id, longer: False
    await sync_days(1)
    assert _missing(engine, bank) == _missing(engine, bank, "A2") == []


@pytest.mark.parametrize(("malformed_days", "readable_days"), [(0, 0), (0, 1), (70, 10)])
@pytest.mark.parametrize("added_by", ["sync", "reconnect"])
async def test_an_account_added_later_with_a_malformed_list_waits_for_its_moved_connection(
    sync_service, engine, bank, user_id, sync_days, added_by, malformed_days, readable_days
):
    """A server that moves to v2 may not describe the connection at first. Stored again, all would count twice."""
    bank.is_v1 = True
    await sync_service.connect(user_id, "fake", "first")
    await sync_days(80)  # Longer than an account is held back.
    bank.accounts = ["A1", "A2"]
    bank.is_malformed = lambda account_id, longer: account_id == "A2"
    if added_by == "sync":
        await sync_days(0.25)
    else:
        bank.revoked = {"first"}
        bank.now += timedelta(hours=6)
        await sync_service.connect(user_id, "fake", "second")
    await sync_days(malformed_days)
    # From now on, recent transactions are stored, but its history is still missing.
    bank.is_malformed = lambda account_id, longer: account_id == "A2" and longer
    await sync_days(readable_days)

    def stored() -> tuple[set[str], int]:
        """The connection ids of the accounts, and the most copies of any transaction."""
        with Session(engine) as session:
            connection_ids = set(session.scalars(select(Connection.external_id).join(Account)))
            copies = Counter(session.scalars(select(Transaction.external_id)))
        return connection_ids, max(copies.values())

    bank.is_v1 = bank.is_described = False
    await sync_days(3)
    assert stored() == ({"bank.com"}, 1)

    bank.is_described = True
    bank.is_malformed = lambda account_id, longer: False
    await sync_days(2)
    assert stored() == ({"CON-1"}, 1)
    assert _missing(engine, bank) == _missing(engine, bank, "A2") == []
