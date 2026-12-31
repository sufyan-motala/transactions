"""Random sequences of syncs against a provider that keeps the ``Provider`` contract never store a transaction twice.

The bank below knows which transaction every record is about, whatever its id, so a pending transaction and what it
posted as count as one. Each sequence is a list of steps, so a failing one can be cut down by leaving steps out.
"""

import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import (
    INVALID_HISTORY_CODE,
    PARTIAL_FETCH_CODE,
    Account,
    Connection,
    FetchIssue,
    FetchResult,
    ProviderUnavailableError,
    Transaction,
)
from transactions_web import models
from transactions_web import sync as sync_module

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
FIRST_HISTORY = sync_module.INITIAL_HISTORY
ACCOUNTS = ((0, "A1"), (0, "A2"), (1, "A1"))
"""(bank, account id). An id is only unique within its connection, so two banks share one."""

SEEDS = range(100, 200)
"""They include one that stored a transaction twice before the longer fetch replaced vanished pending ones (155)."""

type Step = tuple[str, *tuple[object, ...]]


@dataclass
class Purchase:
    number: int
    account: tuple[int, str]
    seen_from: datetime
    """When the provider first returns it."""
    made_at: datetime
    dated: bool = True
    """Whether it has a date while pending."""
    keeps_id: bool = False
    """Whether it posts under the id it had while pending."""
    posted_at: datetime | None = None
    backdated: bool = False
    """Whether it posted with a date shortly before the provider first returned it as posted."""
    dropped_at: datetime | None = None

    def record(self, connection_id: str, at: datetime) -> Transaction | None:
        """What the provider says of it at a given time."""
        if at < self.seen_from:
            return None
        posted = self.posted_at is not None and self.posted_at <= at
        if not posted and self.dropped_at is not None and self.dropped_at <= at:
            return None
        return Transaction(
            id=f"{'T' if posted or self.keeps_id else 'P'}{self.number}",
            connection_id=connection_id,
            account_id=self.account[1],
            amount=Decimal(-self.number),
            description=f"Purchase {self.number}",
            posted_at=self.posted_at - timedelta(seconds=self.backdated * 10) if self.posted_at and posted else None,
            transacted_at=self.made_at if posted or self.dated else None,
            pending=not posted,
        )


@dataclass
class Bank:
    """What is behind the provider, and how the provider currently answers."""

    now: datetime = NOW
    purchases: list[Purchase] = field(default_factory=list)
    opened: dict[tuple[int, str], datetime] = field(default_factory=lambda: {ACCOUNTS[0]: NOW})
    problems: dict[int, tuple[str, datetime]] = field(default_factory=dict)
    """Per bank: the kind of problem, and since when."""
    notice: bool = False
    failure: str | None = None
    """How the next sync's requests fail."""
    posts_between_requests: bool = False
    backdates: bool = False
    """Whether those are dated before the first request."""
    requests: int = 0
    """In the current sync."""
    issues: list[FetchIssue] = field(default_factory=list)
    """Those of the first response of the last sync that got one. A longer fetch's own must not keep pending ones."""

    def pending(self) -> list[Purchase]:
        return [p for p in self.purchases if p.posted_at is None and p.dropped_at is None]

    def fetch(self, start: datetime, end: datetime) -> FetchResult:
        self.requests += 1
        longer = start <= end - FIRST_HISTORY
        if self.failure == "all" or (self.failure == "longer" and longer):
            raise ProviderUnavailableError("Busy.")
        result = FetchResult(connections=[], accounts=[], transactions=[], issues=[])
        if self.notice:
            result.issues.append(FetchIssue("gen.", "A bank may need attention."))
        if self.failure == "partial" and longer:
            result.issues.append(FetchIssue(PARTIAL_FETCH_CODE, "Older transactions were not fetched."))
            start = end - timedelta(days=30)
        for bank in sorted({bank for bank, _ in self.opened}):
            self._add_bank(result, bank, start, end)
        if self.requests == 1:
            self.issues = list(result.issues)
            if self.posts_between_requests:
                for purchase in self.pending():
                    purchase.posted_at = self.now + timedelta(seconds=1)
                    purchase.backdated = self.backdates
                self.now += timedelta(seconds=2)
        return result

    def _add_bank(self, result: FetchResult, bank: int, start: datetime, end: datetime) -> None:
        domain = f"bank{bank}.com"
        connection_id = f"CON-{bank}"
        problem, since = self.problems.get(bank, (None, self.now))
        if problem == "missing":
            return
        result.connections.append(Connection(connection_id, domain, domain, f"https://{domain}"))
        if problem in ("named", "named, current"):
            result.issues.append(FetchIssue("con.auth", "Sign in again.", connection_id))
        at = since if problem in ("named", "stale") else self.now
        for account, opened in self.opened.items():
            if account[0] != bank or opened > at:
                continue
            result.accounts.append(Account(account[1], connection_id, account[1], "CAD", Decimal(100), at))
            if problem == "unreadable":
                result.issues.append(FetchIssue(INVALID_HISTORY_CODE, "Skipped.", connection_id, account[1]))
                continue
            for purchase in self.purchases:
                if purchase.account == account and (record := purchase.record(connection_id, at)):
                    date = record.posted_at or record.transacted_at
                    if date is None or start <= date < end:
                        result.transactions.append(record)


def random_steps(rng: random.Random) -> list[Step]:
    choices: list[tuple[int, Callable[[], Step]]] = [
        (10, lambda: ("sync", rng.choice([None, None, None, "all", "longer", "partial"]))),
        (6, lambda: ("wait", rng.choice([1, 6, 25, 24 * 5, 24 * 20, 24 * 80]))),
        (6, lambda: ("pending", rng.randrange(3), rng.random() < 0.7, rng.random() < 0.3)),
        (3, lambda: ("purchase", rng.randrange(3), rng.choice([0, 1, 5, 13]))),
        (5, lambda: ("post", rng.randrange(4))),
        (1, lambda: ("drop", rng.randrange(4))),
        (4, lambda: ("open", rng.randrange(1, 3))),
        (4, lambda: ("break", rng.randrange(2), rng.choice(PROBLEMS))),
        (3, lambda: ("fix", rng.randrange(2))),
        (1, lambda: ("notice", rng.random() < 0.2)),
        (8, lambda: ("sync, posting between requests", rng.random() < 0.5)),
    ]
    weights = [weight for weight, _ in choices]
    return [rng.choices(choices, weights)[0][1]() for _ in range(rng.randrange(5, 40))]


PROBLEMS = ("named", "named, current", "stale", "missing", "unreadable")


@dataclass(frozen=True)
class Duplicate:
    number: int
    records: tuple[tuple[str, str], ...]
    """(connection id, transaction id) of each copy."""
    reported: bool
    """Whether a problem that may cover the account was reported by the sync, so its pending ones are kept."""


class Runner:
    """Runs sequences, each as a new user, on the real sync code."""

    active: ClassVar[Bank]

    def __init__(self, sync_service, engine):
        self.sync_service = sync_service
        self.engine = engine
        self.users = 0

    async def run(self, steps: list[Step]) -> list[Duplicate]:
        """The first duplicates that no reported problem explains."""
        bank = Runner.active = Bank()
        with Session(self.engine) as session:
            self.users += 1
            user = models.User(username=f"user{self.users}", password_hash="unused")
            session.add(user)
            session.commit()
            user_id = user.id
        await self.sync_service.connect(user_id, "fake", "token")
        for step in steps:
            bank.now += timedelta(minutes=20)
            if await self._take(bank, user_id, step):
                unexplained = [copy for copy in self._duplicates(bank, user_id) if not copy.reported]
                if unexplained:
                    return unexplained
        return []

    async def _take(self, bank: Bank, user_id: int, step: Step) -> bool:
        """Whether the step synced."""
        match step:
            case ("wait", int(hours)):
                bank.now += timedelta(hours=hours)
            case ("pending", int(account), bool(dated), bool(keeps_id)):
                number = len(bank.purchases) + 1
                bank.purchases.append(Purchase(number, ACCOUNTS[account], bank.now, bank.now, dated, keeps_id))
            case ("purchase", int(account), int(days)):
                made_at = bank.now - timedelta(days=days)
                number = len(bank.purchases) + 1
                bank.purchases.append(Purchase(number, ACCOUNTS[account], bank.now, made_at, posted_at=made_at))
            case ("post", int(index)) if pending := bank.pending():
                pending[index % len(pending)].posted_at = bank.now
            case ("drop", int(index)) if pending := bank.pending():
                pending[index % len(pending)].dropped_at = bank.now
            case ("open", int(account)):
                bank.opened.setdefault(ACCOUNTS[account], bank.now)
            case ("break", int(index), str(problem)):
                bank.problems.setdefault(index, (problem, bank.now))
            case ("fix", int(index)):
                bank.problems.pop(index, None)
            case ("notice", bool(notice)):
                bank.notice = notice
            case ("sync", failure):
                bank.failure = failure if isinstance(failure, str) else None
                await self._sync(bank, user_id)
                bank.failure = None
                return True
            case ("sync, posting between requests", bool(backdated)):
                bank.posts_between_requests = True
                bank.backdates = backdated
                await self._sync(bank, user_id)
                bank.posts_between_requests = False
                return True
        return False

    async def _sync(self, bank: Bank, user_id: int) -> None:
        bank.requests = 0
        with Session(self.engine) as session:
            link_ids = session.scalars(select(models.Link.id).where(models.Link.user_id == user_id)).all()
        for link_id in link_ids:
            await self.sync_service.sync_link(link_id)
        with Session(self.engine) as session:
            links = session.scalars(select(models.Link).where(models.Link.user_id == user_id)).all()
            assert not any(link.last_sync_error == sync_module.UNEXPECTED_ERROR for link in links)

    def _duplicates(self, bank: Bank, user_id: int) -> list[Duplicate]:
        with Session(self.engine) as session:
            rows = session.execute(
                select(
                    models.Connection.external_id,
                    models.Account.external_id,
                    models.Transaction.external_id,
                )
                .join(models.Account, models.Account.connection_id == models.Connection.id)
                .join(models.Transaction, models.Transaction.account_id == models.Account.id)
                .join(models.Link, models.Link.id == models.Connection.link_id)
                .where(models.Link.user_id == user_id)
                .order_by(models.Transaction.id)
            ).all()
        copies = Counter(int(transaction_id[1:]) for _, _, transaction_id in rows)
        duplicates = []
        for number in (number for number, count in copies.items() if count > 1):
            records = [row for row in rows if int(row[2][1:]) == number]
            reported = any(
                (issue.connection_id or connection_id) == connection_id
                and (issue.account_id or account_id) == account_id
                for issue in bank.issues
                for connection_id, account_id, _ in records
            )
            duplicates.append(Duplicate(number, tuple((c, t) for c, _, t in records), reported))
        return duplicates


@pytest.fixture
def runner(sync_service, engine, fake_provider, monkeypatch) -> Runner:
    async def fetch(self, start, end=None):
        return Runner.active.fetch(start, end or Runner.active.now)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    monkeypatch.setattr(sync_module, "utcnow", lambda: Runner.active.now)
    return Runner(sync_service, engine)


@pytest.mark.parametrize("seed", SEEDS)
async def test_no_transaction_is_stored_twice_unless_a_reported_problem_explains_it(runner, seed):
    steps = random_steps(random.Random(seed))
    assert await runner.run(steps) == [], steps


@pytest.mark.parametrize("backdated", [False, True])
async def test_a_pending_transaction_that_posts_between_two_requests_is_stored_once(runner, engine, backdated):
    """The shortest sequence found: another bank's problem makes the second sync ask twice."""
    steps: list[Step] = [
        ("break", 0, "named, current"),
        ("open", 2),
        ("sync", None),
        ("pending", 2, True, False),
        ("sync, posting between requests", backdated),
    ]
    assert await runner.run(steps) == []
    assert Runner.active.requests == 2
    with Session(engine) as session:
        assert session.scalars(select(models.Transaction.external_id)).all() == ["T1"]


async def test_a_pending_transaction_that_posts_before_a_new_accounts_history_is_fetched_is_kept(runner, engine):
    """The longer fetch replaces the first, so one that ended when the sync began would leave it out."""
    steps: list[Step] = [
        ("pending", 0, True, False),
        ("sync", None),
        ("open", 1),
        ("sync, posting between requests", False),
    ]
    assert await runner.run(steps) == []
    assert Runner.active.requests == 2
    with Session(engine) as session:
        assert session.scalars(select(models.Transaction.external_id)).all() == ["T1"]
