"""Sample data for demos and trying the apps out, without a bank or the network.

The data is generated, not fetched. Each day's transactions are derived only
from the seed in the credentials and the date, so fetching the same period
again returns the same records, while each new day brings new ones.

Generating is CPU-only and runs in a worker thread, so it doesn't hold up an
event loop serving other requests.
"""

import asyncio
import hashlib
import random
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from ...errors import AuthenticationError
from ...models import Account, Connection, FetchResult, Transaction
from ..base import Credentials, Provider

LOCAL_TIMEZONE = ZoneInfo("America/Toronto")
"""Where the sample customer lives; local days decide when things happen."""
CURRENCY = "CAD"
RANDOM_SEED = "random"
"""Setup token asking for a random seed, so each connection gets its own data."""
SEED_LENGTH = 16
"""Hex digits in a seed. Any setup token is hashed down to this, so credentials stay tiny."""

BANK = Connection(
    id="demo-maple",
    name="Maple Leaf Bank",
    institution_id="demo-maple",
    institution_url="https://maple-leaf-bank.example",
)
CARD_ISSUER = Connection(
    id="demo-northern",
    name="Northern Lights Card Services",
    institution_id="demo-northern",
    institution_url="https://northern-lights.example",
)
CHEQUING, SAVINGS, CARD = "chequing", "savings", "visa"
ACCOUNT_NAMES = {CHEQUING: "Everyday Chequing", SAVINGS: "High Interest Savings", CARD: "Rewards Visa"}
ACCOUNT_CONNECTIONS = {CHEQUING: BANK.id, SAVINGS: BANK.id, CARD: CARD_ISSUER.id}

CREDIT_LIMIT = Decimal("5000.00")
BALANCE_WINDOWS = {CHEQUING: timedelta(days=60), SAVINGS: timedelta(days=60), CARD: timedelta(days=30)}
"""Balances are a base amount plus the posted transactions within this window,
so they move with the transactions without drifting over the months."""

PAYROLL_ANCHOR = date(2026, 1, 2)
"""A payday (a Friday). Pay arrives every second Friday from here."""

GROCERIES = ("Northside Grocery", "Maple Market", "Fresh Harvest Foods", "Corner Grocer")
COFFEE = ("Harbour Coffee Co.", "Second Cup of Joe", "Beaver Bakery & Café")
RESTAURANTS = ("Poutine Palace", "Pho Saigon", "The Shawarma Spot", "Lakeview Pizza", "Sushi on Queen")
SHOPS = ("Online Marketplace", "Canuck Hardware", "Northern Outfitters", "Pages Bookstore")
SUBSCRIPTIONS = {
    5: ("StreamFlix", "16.49"),
    12: ("Tunes+ Music", "10.99"),
    18: ("CloudBox Storage", "3.99"),
}
"""Day of the month: (merchant, amount) charged to the card."""


@dataclass(frozen=True)
class _Profile:
    """The parts of the sample customer that stay the same for a seed."""

    pay: Decimal
    rent: Decimal
    savings_transfer: Decimal
    chequing_base: Decimal
    savings_base: Decimal
    card_number: str
    employer: str


class DemoProvider(Provider):
    """Generates believable Canadian sample accounts; credentials hold only a ``seed``."""

    name = "demo"
    display_name = "Demo Bank"
    description = "Sample accounts with generated transactions. No real bank is contacted."
    sample_data = True

    @classmethod
    async def connect(cls, setup_token: str, client: httpx.AsyncClient) -> Credentials:
        """The seed is a hash of the setup token; blank or ``random`` picks a random one.

        Hashing keeps the stored credentials the same small size whatever the token,
        while the same token still gives the same data.
        """
        token = setup_token.strip()
        if not token or token == RANDOM_SEED:
            return {"seed": secrets.token_hex(SEED_LENGTH // 2)}
        return {"seed": _digest(token)[:SEED_LENGTH]}

    async def fetch(self, start: datetime, end: datetime | None = None) -> FetchResult:
        end = end or datetime.now(UTC)
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("Datetimes passed to providers must be timezone-aware")
        seed = self.credentials.get("seed")
        if not seed:
            raise AuthenticationError("Stored demo credentials have no seed. Reconnect.")
        return await asyncio.to_thread(generate, seed, start, end)


def generate(seed: str, start: datetime, end: datetime) -> FetchResult:
    """Accounts as of ``end``, with the transactions that happened in ``[start, end)``."""
    # Hashed once, so the per-day generators are seeded from a short string whatever the seed's length.
    seed = _digest(seed)
    profile = _profile(seed)
    earliest = min(start, end - max(BALANCE_WINDOWS.values()))
    transactions = [
        transaction
        for day in _days(earliest, end)
        for transaction in _transactions_on(seed, profile, day, end)
        if transaction.transacted_at is not None and transaction.transacted_at < end
    ]

    accounts = [_account(profile, account_id, transactions, end) for account_id in ACCOUNT_NAMES]
    return FetchResult(
        connections=[BANK, CARD_ISSUER],
        accounts=accounts,
        transactions=[
            transaction
            for transaction in transactions
            if transaction.transacted_at is not None and transaction.transacted_at >= start
        ],
        issues=[],
    )


def _profile(seed: str) -> _Profile:
    rng = random.Random(f"{seed}:profile")
    return _Profile(
        pay=_cents(rng, 2_250_00, 3_150_00),
        rent=Decimal(rng.choice(("1750.00", "1850.00", "1925.00", "2100.00"))),
        savings_transfer=Decimal(rng.choice(("150.00", "200.00", "250.00", "300.00"))),
        chequing_base=_cents(rng, 1_200_00, 2_400_00),
        savings_base=_cents(rng, 8_000_00, 15_000_00),
        card_number=f"{rng.randrange(10_000):04d}",
        employer=rng.choice(("ACME CORP", "TRUE NORTH LOGISTICS", "MAPLE SOFTWARE INC", "LAKESHORE HEALTH")),
    )


def _days(start: datetime, end: datetime) -> Iterator[date]:
    day = start.astimezone(LOCAL_TIMEZONE).date()
    last = end.astimezone(LOCAL_TIMEZONE).date()
    while day <= last:
        yield day
        day += timedelta(days=1)


class _Day:
    """Builds one local day's transactions, numbering them so ids are stable."""

    def __init__(self, seed: str, day: date, end: datetime) -> None:
        self.rng = random.Random(f"{seed}:{day.isoformat()}")
        self.day = day
        self.end = end
        self.transactions: list[Transaction] = []

    def add(
        self,
        account_id: str,
        amount: Decimal,
        description: str,
        payee: str,
        category: str,
        hour: float,
        posting_days: int = 0,
    ) -> None:
        """A transaction at ``hour`` local time, posting ``posting_days`` later.

        It is pending until it posts, so the last few days' card purchases are pending.
        """
        transacted_at = datetime.combine(self.day, time(), LOCAL_TIMEZONE) + timedelta(hours=hour)
        posted_at = (transacted_at + timedelta(days=posting_days)).astimezone(UTC)
        pending = posted_at > self.end
        number = len(self.transactions) + 1
        self.transactions.append(
            Transaction(
                id=f"{self.day:%Y%m%d}-{account_id}-{number:02d}",
                connection_id=ACCOUNT_CONNECTIONS[account_id],
                account_id=account_id,
                amount=amount,
                description=description,
                posted_at=None if pending else posted_at,
                transacted_at=transacted_at.astimezone(UTC),
                pending=pending,
                payee=payee,
                extra={"category": category},
            )
        )

    def hour(self, earliest: float, latest: float) -> float:
        return round(self.rng.uniform(earliest, latest), 2)

    def card_purchase(self, merchants: tuple[str, ...], low: int, high: int, category: str, hours: tuple[int, int]):
        merchant = self.rng.choice(merchants)
        self.add(
            CARD,
            -_cents(self.rng, low, high),
            f"{merchant.upper()} TORONTO ON",
            merchant,
            category,
            self.hour(*hours),
            posting_days=self.rng.choice((1, 1, 2)),
        )


def _transactions_on(seed: str, profile: _Profile, day: date, end: datetime) -> list[Transaction]:
    today = _Day(seed, day, end)
    rng = today.rng
    weekday = day.weekday() < 5
    month_end = (day + timedelta(days=1)).day == 1

    # Chequing: pay, rent, bills, saving and paying off the card.
    if (day - PAYROLL_ANCHOR).days % 14 == 0:
        today.add(CHEQUING, profile.pay, f"PAYROLL DEPOSIT {profile.employer}", profile.employer.title(), "income", 6)
        today.add(CHEQUING, -profile.savings_transfer, "TRANSFER TO SAVINGS", "Transfer to Savings", "transfer", 9)
        today.add(SAVINGS, profile.savings_transfer, "TRANSFER FROM CHEQUING", "Transfer from Chequing", "transfer", 9)
    if day.day == 1:
        today.add(CHEQUING, -profile.rent, "E-TRANSFER SENT RENT", "Rent", "housing", 8)
    if day.day == 15:
        today.add(CHEQUING, -_cents(rng, 68_00, 142_00), "LAKESHORE HYDRO PAP", "Lakeshore Hydro", "utilities", 7)
    if day.day == 9:
        today.add(CHEQUING, -_cents(rng, 38_00, 96_00), "TRUE NORTH GAS PAP", "True North Gas", "utilities", 7)
    if day.day == 22:
        payment = _cents(rng, 450_00, 950_00)
        description = f"NORTHERN LIGHTS VISA ****{profile.card_number}"
        today.add(CHEQUING, -payment, f"BILL PAYMENT {description}", "Northern Lights Visa", "transfer", 10)
        today.add(CARD, payment, "PAYMENT - THANK YOU", "Payment", "transfer", 10)
    if month_end:
        interest = (profile.savings_base * Decimal("0.0025")).quantize(Decimal("0.01"))
        today.add(SAVINGS, interest, "INTEREST PAID", "Interest", "interest", 23)

    # Card: everyday spending, subscriptions and the odd refund.
    if day.day == 20:
        today.add(CARD, -Decimal("65.00"), "MAPLE MOBILE WIRELESS", "Maple Mobile", "phone", 3, posting_days=1)
    if subscription := SUBSCRIPTIONS.get(day.day):
        merchant, amount = subscription
        today.add(CARD, -Decimal(amount), f"{merchant.upper()} SUBSCRIPTION", merchant, "subscriptions", 4, 1)
    if weekday and rng.random() < 0.75:
        today.add(CARD, -Decimal("3.35"), "PRESTO FARE TORONTO ON", "PRESTO", "transit", today.hour(7.5, 9), 1)
    if rng.random() < (0.65 if weekday else 0.35):
        today.card_purchase(COFFEE, 3_45, 7_80, "coffee", (7, 11))
    if rng.random() < 0.3:
        today.card_purchase(GROCERIES, 24_00, 185_00, "groceries", (11, 20))
    if rng.random() < (0.2 if weekday else 0.45):
        today.card_purchase(RESTAURANTS, 16_00, 96_00, "restaurants", (12, 21))
    if rng.random() < 0.1:
        today.card_purchase(SHOPS, 12_00, 140_00, "shopping", (10, 20))
    if rng.random() < 0.04:
        merchant = rng.choice(SHOPS)
        today.add(CARD, _cents(rng, 15_00, 80_00), f"REFUND {merchant.upper()}", merchant, "refund", today.hour(9, 17))
    return today.transactions


def _account(profile: _Profile, account_id: str, transactions: list[Transaction], end: datetime) -> Account:
    since = end - BALANCE_WINDOWS[account_id]
    mine = [transaction for transaction in transactions if transaction.account_id == account_id]
    posted = sum(
        (t.amount for t in mine if not t.pending and t.posted_at is not None and t.posted_at >= since), Decimal(0)
    )
    pending = sum((t.amount for t in mine if t.pending), Decimal(0))

    if account_id == CARD:
        balance = posted
        available = CREDIT_LIMIT + balance + pending
        extra = {"credit_limit": str(CREDIT_LIMIT)}
    else:
        base = profile.chequing_base if account_id == CHEQUING else profile.savings_base
        balance = base + posted
        available = balance + pending
        extra = {}
    return Account(
        id=account_id,
        connection_id=ACCOUNT_CONNECTIONS[account_id],
        name=ACCOUNT_NAMES[account_id],
        currency=CURRENCY,
        balance=balance,
        balance_date=end.astimezone(UTC),
        available_balance=available,
        extra=extra,
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _cents(rng: random.Random, low: int, high: int) -> Decimal:
    """A random amount from ``low`` to ``high`` cents, with exactly two decimal places."""
    return Decimal(rng.randint(low, high)).scaleb(-2)
