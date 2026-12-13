import re
import socket
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest

from transactions_core import PROVIDERS, AuthenticationError, DemoProvider, FetchResult, get_provider_class
from transactions_core.providers.demo import provider as demo_provider
from transactions_core.providers.demo.provider import SEED_LENGTH

pytestmark = pytest.mark.anyio

END = datetime(2026, 12, 13, 15, 30, tzinfo=UTC)
START = END - timedelta(days=90)
TORONTO = ZoneInfo("America/Toronto")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """The demo provider must not resolve or request anything."""

    def refuse(*args, **kwargs):
        raise AssertionError("the demo provider used the network")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def refusing_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the demo provider requested {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def fetch(seed: str = "seed-1", start: datetime = START, end: datetime = END) -> FetchResult:
    async with refusing_client() as client:
        return await DemoProvider({"seed": seed}, client).fetch(start, end)


def test_is_registered_as_a_sample_data_provider():
    assert get_provider_class("demo") is DemoProvider
    assert DemoProvider.sample_data
    assert [provider.name for provider in PROVIDERS.values() if provider.sample_data] == ["demo"]
    assert not get_provider_class("simplefin").sample_data


async def test_connect_derives_the_seed_from_the_token_without_the_network():
    async with refusing_client() as client:
        seed = await DemoProvider.connect(" my-seed ", client)
        assert seed == await DemoProvider.connect("my-seed", client)
        assert seed != await DemoProvider.connect("other-seed", client)
        random_seed = await DemoProvider.connect("random", client)
        blank_seed = await DemoProvider.connect("", client)
    assert random_seed["seed"] and blank_seed["seed"]
    assert random_seed["seed"] not in ("random", blank_seed["seed"])
    for credentials in (seed, random_seed, blank_seed):
        assert re.fullmatch(f"[0-9a-f]{{{SEED_LENGTH}}}", credentials["seed"])


async def test_a_huge_token_still_gives_tiny_credentials():
    async with refusing_client() as client:
        credentials = await DemoProvider.connect("x" * 5_000_000, client)

    assert credentials.keys() == {"seed"}
    assert len(credentials["seed"]) == SEED_LENGTH


async def test_a_long_stored_seed_is_hashed_once_not_per_day(monkeypatch):
    seed = "y" * 100_000
    digests = []
    real_digest = demo_provider._digest
    monkeypatch.setattr(demo_provider, "_digest", lambda text: digests.append(len(text)) or real_digest(text))

    result = await fetch(seed)

    assert result.transactions
    assert digests == [len(seed)]


async def test_generating_runs_off_the_event_loop(monkeypatch):
    threads = []
    real_generate = demo_provider.generate

    def generate(*args):
        threads.append(threading.current_thread())
        return real_generate(*args)

    monkeypatch.setattr(demo_provider, "generate", generate)
    await fetch()

    assert threads and threads[0] is not threading.main_thread()


async def test_two_banks_with_cad_accounts():
    result = await fetch()

    assert [connection.name for connection in result.connections] == [
        "Maple Leaf Bank",
        "Northern Lights Card Services",
    ]
    assert {(account.connection_id, account.name) for account in result.accounts} == {
        ("demo-maple", "Everyday Chequing"),
        ("demo-maple", "High Interest Savings"),
        ("demo-northern", "Rewards Visa"),
    }
    for account in result.accounts:
        assert account.currency == "CAD"
        assert isinstance(account.balance, Decimal)
        assert account.balance_date == END
    assert result.issues == []


async def test_same_seed_and_period_give_the_same_data():
    assert await fetch() == await fetch()


async def test_different_seeds_give_different_data():
    assert (await fetch("seed-1")).transactions != (await fetch("seed-2")).transactions


async def test_later_fetches_keep_earlier_days_and_add_new_ones():
    earlier = await fetch(end=END - timedelta(days=3))
    later = await fetch(end=END)

    earlier_ids = {t.id for t in earlier.transactions}
    later_by_id = {t.id: t for t in later.transactions}
    # Days in both windows keep their transactions; pending ones may have posted since.
    old_enough = [t for t in earlier.transactions if not t.pending]
    assert all(later_by_id[t.id] == t for t in old_enough)
    assert set(later_by_id) - earlier_ids


async def test_amounts_are_exact_decimals_and_times_are_utc_within_the_window():
    result = await fetch()

    assert len(result.transactions) > 150
    for transaction in result.transactions:
        assert isinstance(transaction.amount, Decimal)
        assert transaction.amount == transaction.amount.quantize(Decimal("0.01"))
        assert transaction.amount != 0
        assert transaction.transacted_at is not None
        assert transaction.transacted_at.utcoffset() == timedelta(0)
        assert START <= transaction.transacted_at < END
        if transaction.posted_at is not None:
            assert transaction.posted_at.utcoffset() == timedelta(0)
            assert transaction.posted_at <= END
    assert len({(t.account_id, t.id) for t in result.transactions}) == len(result.transactions)


async def test_recent_card_purchases_are_pending():
    result = await fetch()
    pending = [t for t in result.transactions if t.pending]

    assert pending
    for transaction in pending:
        assert transaction.posted_at is None
        assert transaction.transacted_at is not None
        assert transaction.transacted_at > END - timedelta(days=3)
    older = [t for t in result.transactions if t.transacted_at and t.transacted_at < END - timedelta(days=3)]
    assert not any(t.pending for t in older)


async def test_everyday_life_is_there():
    payees = {transaction.payee for transaction in (await fetch()).transactions}

    for payee in ("Rent", "PRESTO", "StreamFlix", "Maple Mobile", "Lakeshore Hydro", "Payment", "Interest"):
        assert payee in payees
    categories = {transaction.extra["category"] for transaction in (await fetch()).transactions}
    assert {"income", "groceries", "coffee", "restaurants", "transit", "subscriptions"} <= categories


async def test_payroll_is_every_second_friday():
    paydays = sorted(
        t.transacted_at.astimezone(TORONTO).date()
        for t in (await fetch()).transactions
        if t.extra["category"] == "income" and t.transacted_at
    )

    assert len(paydays) >= 6
    assert all(day.weekday() == 4 for day in paydays)
    assert all(later - earlier == timedelta(days=14) for earlier, later in zip(paydays, paydays[1:], strict=False))


async def test_card_payment_appears_on_both_sides():
    transactions = (await fetch()).transactions
    from_chequing = [t.amount for t in transactions if t.account_id == "chequing" and "VISA" in t.description]
    to_card = [t.amount for t in transactions if t.account_id == "visa" and t.payee == "Payment"]

    assert from_chequing and sorted(-amount for amount in from_chequing) == sorted(to_card)


async def test_balances_look_like_a_real_customer():
    accounts = {account.id: account for account in (await fetch()).accounts}

    assert accounts["chequing"].balance > 0
    assert accounts["savings"].balance > 0
    assert accounts["visa"].balance < 0
    assert accounts["visa"].available_balance is not None
    assert 0 < accounts["visa"].available_balance < Decimal(accounts["visa"].extra["credit_limit"])


async def test_rejects_naive_datetimes():
    with pytest.raises(ValueError):
        await fetch(start=datetime(2026, 1, 1))


async def test_credentials_without_a_seed_are_rejected():
    async with refusing_client() as client:
        with pytest.raises(AuthenticationError):
            await DemoProvider({}, client).fetch(START, END)
