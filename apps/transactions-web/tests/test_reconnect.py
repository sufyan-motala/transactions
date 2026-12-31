"""Reconnecting after access was revoked, which is what the sync error tells the user to do."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchIssue, FetchResult, ProviderUnavailableError
from transactions_core.providers.registry import PROVIDERS
from transactions_core.security import Encryptor
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction, User

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
MONTH = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC), ZoneInfo("UTC"))


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    class Clock:
        value = NOW

    monkeypatch.setattr(sync_module, "utcnow", lambda: Clock.value)
    return Clock


@pytest.fixture
def bank(fake_provider, monkeypatch, make_result, make_transaction):
    """A provider whose answer depends on the token: an exception set in ``failures``, else ``result``."""

    class Bank(fake_provider):
        failures: ClassVar[dict[str, Exception]] = {}
        results: ClassVar[dict[str, FetchResult]] = {}
        fetched: ClassVar[list[str]] = []

        async def fetch(self, start, end=None):
            token = self.credentials["token"]
            Bank.fetched.append(token)
            if token in Bank.failures:
                raise Bank.failures[token]
            result = Bank.results.get(token) or Bank.result
            assert isinstance(result, FetchResult)
            return replace(result, transactions=[t for t in result.transactions if t.posted_at >= start])

    Bank.result = make_result(
        [
            make_transaction("OLD", NOW - timedelta(days=80), amount="-5.00"),
            make_transaction("NEW", NOW - timedelta(days=2), amount="-20.00"),
        ]
    )
    monkeypatch.setitem(PROVIDERS, Bank.name, Bank)
    return Bank


def _tokens(engine, service) -> list[str]:
    with Session(engine) as session:
        links = session.scalars(select(Link).order_by(Link.id)).all()
        return [service._encryptor.decrypt(link.encrypted_credentials) for link in links]


def _transactions(engine) -> list[str]:
    with Session(engine) as session:
        return sorted(session.scalars(select(Transaction.external_id)))


REVOKED = AuthenticationError("Access was revoked. Reconnect.")


async def test_reconnecting_after_access_was_revoked_does_not_duplicate(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    await sync_service.connect(user_id, "fake", "first")
    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
        session.scalars(select(Account)).one().name = "stale"
        session.commit()

    # Revoked long enough that a first sync no longer reaches the oldest transaction.
    frozen_now.value = NOW + timedelta(days=30)
    bank.failures["first"] = REVOKED
    await sync_service.sync_link(link_id)
    bank.result = replace(
        bank.result, transactions=[*bank.result.transactions, make_transaction("GAP", NOW + timedelta(days=9))]
    )
    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["GAP", "NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        assert (link.id, link.last_sync_error, link.last_synced_at) == (link_id, None, frozen_now.value)
        assert session.scalars(select(Account)).one().name == "Chequing"
        assert queries.spent_by_month(session, user_id, *MONTH) == {"October 2026": {"CAD": Decimal("20.00")}}


async def test_reconnecting_before_the_failure_was_noticed_does_not_duplicate(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED

    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']


async def test_disconnecting_the_new_link_just_before_it_is_merged_keeps_the_old_one(
    sync_service, engine, user_id, bank
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    writes = []

    def disconnect_first(connection, cursor, statement, parameters, context, executemany):
        # The first write after asking whether the old credentials still work is the merge's.
        if bank.fetched == ["first", "second", "first"] and statement.startswith("UPDATE links") and not writes:
            writes.append(statement)
            with Session(engine) as other:
                other.execute(delete(Link).where(Link.id == select(func.max(Link.id)).scalar_subquery()))
                other.commit()

    event.listen(engine, "before_cursor_execute", disconnect_first)

    await sync_service.connect(user_id, "fake", "second")

    assert writes
    assert _tokens(engine, sync_service) == ['{"token": "first"}']
    assert _transactions(engine) == ["NEW", "OLD"]


async def test_reconnecting_keeps_what_was_hidden(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    with Session(engine) as session:
        session.scalars(select(Account)).one().hidden = True
        session.commit()
    bank.failures["first"] = REVOKED

    await sync_service.connect(user_id, "fake", "second")

    with Session(engine) as session:
        assert session.scalars(select(Account)).one().hidden is True


async def test_reconnecting_after_the_secret_key_changed_does_not_duplicate(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    sync_service._encryptor = Encryptor.from_secret("another-secret-key-that-is-long-enough")

    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']


@pytest.mark.parametrize("failure", [None, ProviderUnavailableError("Down."), RuntimeError("bug")])
async def test_a_link_that_may_still_work_is_left_alone(sync_service, engine, user_id, bank, failure):
    await sync_service.connect(user_id, "fake", "first")
    if failure:
        bank.failures["first"] = failure

    await sync_service.connect(user_id, "fake", "second")

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']


async def test_a_revoked_link_to_other_accounts_is_left_alone(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    bank.results["second"] = replace(
        bank.result, accounts=[replace(bank.result.accounts[0], id="ACT-2")], transactions=[]
    )
    bank.fetched.clear()

    await sync_service.connect(user_id, "fake", "second")

    assert bank.fetched == ["second"]
    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']
    assert _transactions(engine) == ["NEW", "OLD"]


@pytest.mark.parametrize("change", ["institution", "currency"])
async def test_the_same_ids_at_another_bank_are_not_the_same_account(sync_service, engine, user_id, bank, change):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    if change == "institution":
        other = replace(bank.result, connections=[replace(bank.result.connections[0], institution_id="other")])
    else:
        other = replace(bank.result, accounts=[replace(bank.result.accounts[0], currency="USD")])
    bank.results["second"] = other

    await sync_service.connect(user_id, "fake", "second")

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']


async def test_another_users_link_is_never_taken_over(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    with Session(engine) as session:
        other = User(username="bob", password_hash="unused")
        session.add(other)
        session.commit()
        other_id = other.id

    await sync_service.connect(other_id, "fake", "second")

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']
    with Session(engine) as session:
        assert session.scalars(select(Link.user_id).order_by(Link.id)).all() == [user_id, other_id]


async def test_two_reconnections_at_once_keep_both_tokens(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED

    await asyncio.gather(
        sync_service.connect(user_id, "fake", "second"), sync_service.connect(user_id, "fake", "third")
    )

    # Setup tokens can't be claimed again, so losing one would be worse than a duplicate link.
    assert sorted(_tokens(engine, sync_service)) == ['{"token": "second"}', '{"token": "third"}']


def _with_second_account(result: FetchResult, *transactions) -> FetchResult:
    """``result`` plus ACT-2, holding ``transactions``."""
    return replace(
        result,
        accounts=[*result.accounts, replace(result.accounts[0], id="ACT-2")],
        transactions=[*result.transactions, *(replace(t, account_id="ACT-2") for t in transactions)],
    )


@pytest.mark.parametrize("answer", ["down", "con.auth"])
async def test_a_failed_sync_after_reconnecting_loses_nothing(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, answer
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    both = _with_second_account(bank.result, make_transaction("ONLY-SECOND", NOW - timedelta(days=60)))
    bank.fetched.clear()
    bank.results["second"] = both
    # From the second request with the new token on, the bank gives nothing.
    original = bank.fetch

    async def fetch_once(self, start, end=None):
        if bank.fetched.count("second") == 1 and self.credentials["token"] == "second":
            if answer == "down":
                bank.failures["second"] = ProviderUnavailableError("Down.")
            else:
                issue = FetchIssue("con.auth", "Sign in again.", connection_id="CON-1")
                bank.results["second"] = replace(both, accounts=[], transactions=[], issues=[issue])
        return await original(self, start, end)

    bank.fetch = fetch_once
    await sync_service.connect(user_id, "fake", "second")
    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert _transactions(engine) == ["NEW", "OLD", "ONLY-SECOND"]

    frozen_now.value = NOW + timedelta(hours=6)
    await sync_service.sync_user(user_id)

    assert bank.fetched.count("second") >= 2
    assert _transactions(engine) == ["NEW", "OLD", "ONLY-SECOND"]
    with Session(engine) as session:
        link = session.scalars(select(Link)).one()
        assert (link.last_sync_error, link.sync_issues) == (
            ("Down.", []) if answer == "down" else (None, ["Sign in again."])
        )


async def test_an_error_while_merging_leaves_both_links(sync_service, engine, user_id, bank, monkeypatch):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED

    def fail(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(sync_module, "_stored_result", fail)
    await sync_service.connect(user_id, "fake", "second")

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']
    assert _transactions(engine) == ["NEW", "NEW", "OLD", "OLD"]


async def test_a_pending_transaction_that_posted_meanwhile_is_replaced(
    sync_service, engine, user_id, bank, make_transaction
):
    pending = replace(make_transaction("PENDING", NOW), pending=True)
    bank.results["first"] = replace(bank.result, transactions=[pending])
    await sync_service.connect(user_id, "fake", "first")
    assert _transactions(engine) == ["PENDING"]
    bank.failures["first"] = REVOKED

    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["NEW", "OLD"]


async def test_merging_keeps_pending_that_an_issue_about_a_leftover_account_may_cover(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    """The new link stored the account under two connection ids; the issue names the one no longer returned."""
    pending = replace(make_transaction("PENDING", NOW), pending=True)
    bank.results["first"] = replace(bank.result, transactions=[pending])
    await sync_service.connect(user_id, "fake", "first")
    account = bank.result.accounts[0]
    leftover = replace(account, connection_id="CON-OLD")
    bank.results["second"] = replace(bank.result, accounts=[account, leftover])
    await sync_service.connect(user_id, "fake", "second")
    assert len(_tokens(engine, sync_service)) == 2

    bank.failures["first"] = REVOKED
    issue = FetchIssue("con.auth", "Sign in again", connection_id="CON-OLD", account_id=account.id)
    bank.results["second"] = replace(bank.result, issues=[issue])
    frozen_now.value = NOW + timedelta(hours=6)
    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert "PENDING" in _transactions(engine)


async def test_history_older_than_the_new_link_reaches_is_fetched_soon(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(days=120)
    gap = make_transaction("GAP", NOW + timedelta(days=5))
    bank.result = replace(bank.result, transactions=[*bank.result.transactions, gap])

    await sync_service.connect(user_id, "fake", "second")
    await sync_service.sync_due(timedelta(hours=6))

    assert _transactions(engine) == ["GAP", "NEW", "OLD"]


@pytest.mark.parametrize("hide", ["account", "connection", "link"])
async def test_a_late_reconnection_keeps_what_was_hidden_on_the_new_link(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, hide
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    bank.results["second"] = _with_second_account(bank.result, make_transaction("ONLY-SECOND", NOW))
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        account = session.scalars(select(Account).where(Account.external_id == "ACT-2")).one()
        connection = session.get_one(Connection, account.connection_id)
        row = {"account": account, "connection": connection, "link": session.get_one(Link, connection.link_id)}[hide]
        row.hidden = True
        session.commit()
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=6)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    with Session(engine) as session:
        # ACT-1 was still visible through the old link.
        assert {row.external_id: row.hidden for row in session.scalars(select(Account))} == {
            "ACT-1": False,
            "ACT-2": True,
        }
        assert session.scalars(select(Connection.hidden)).all() == [False]
        assert session.scalars(select(Link.hidden)).all() == [False]


async def test_a_late_reconnection_keeps_a_hidden_bank_that_only_the_new_link_has(
    sync_service, engine, user_id, bank, frozen_now
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    bank.results["second"] = replace(
        bank.result,
        connections=[*bank.result.connections, replace(bank.result.connections[0], id="CON-2")],
        accounts=[*bank.result.accounts, replace(bank.result.accounts[0], connection_id="CON-2")],
    )
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "CON-2")).one().hidden = True
        session.commit()
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=6)

    await sync_service.sync_user(user_id)

    with Session(engine) as session:
        assert {row.external_id: row.hidden for row in session.scalars(select(Connection))} == {
            "CON-1": False,
            "CON-2": True,
        }


def _shown(engine, user_id) -> list[str]:
    """The external ids of the transactions on the dashboard."""
    with Session(engine) as session:
        page = queries.transaction_page(session, session.get_one(User, user_id))
        return sorted(row.transaction.external_id for row in page.rows)


def _hide(engine, level: str, link_index: int) -> None:
    """Hide ACT-1 of the first or second link, or the connection or link above it."""
    with Session(engine) as session:
        link = session.scalars(select(Link).order_by(Link.id)).all()[link_index]
        connection = session.scalars(select(Connection).where(Connection.link_id == link.id)).one()
        account = session.scalars(
            select(Account).where(Account.connection_id == connection.id, Account.external_id == "ACT-1")
        ).one()
        {"account": account, "connection": connection, "link": link}[level].hidden = True
        session.commit()


@pytest.mark.parametrize("late", [False, True])
async def test_accounts_only_a_hidden_old_link_has_stay_hidden(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, late
):
    bank.results["first"] = _with_second_account(bank.result, make_transaction("ONLY-FIRST", NOW))
    await sync_service.connect(user_id, "fake", "first")
    _hide(engine, "link", 0)
    bank.failures["first"] = ProviderUnavailableError("Down.") if late else REVOKED
    await sync_service.connect(user_id, "fake", "second")
    if late:
        bank.failures["first"] = REVOKED
        frozen_now.value = NOW + timedelta(hours=6)
        await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert _transactions(engine) == ["NEW", "OLD", "ONLY-FIRST"]
    assert _shown(engine, user_id) == ["NEW", "OLD"]


async def test_reconnecting_keeps_a_hidden_bank_hidden(sync_service, engine, user_id, bank, make_transaction):
    await sync_service.connect(user_id, "fake", "first")
    _hide(engine, "connection", 0)
    bank.failures["first"] = REVOKED
    bank.results["second"] = _with_second_account(bank.result, make_transaction("ONLY-SECOND", NOW))

    await sync_service.connect(user_id, "fake", "second")

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert _shown(engine, user_id) == []


@pytest.mark.parametrize("hide", ["account", "connection", "link"])
async def test_a_late_reconnection_still_shows_an_account_whose_old_copy_was_hidden(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, hide
):
    bank.results["first"] = _with_second_account(bank.result, make_transaction("ONLY-FIRST", NOW))
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    await sync_service.connect(user_id, "fake", "second")
    _hide(engine, hide, 0)
    before = _shown(engine, user_id)
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=6)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert _shown(engine, user_id) == before == (["NEW", "OLD", "ONLY-FIRST"] if hide == "account" else ["NEW", "OLD"])


@pytest.mark.parametrize("hide", ["account", "connection", "link"])
async def test_a_late_reconnection_keeps_an_account_hidden_on_both_links_hidden(
    sync_service, engine, user_id, bank, frozen_now, hide
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    await sync_service.connect(user_id, "fake", "second")
    _hide(engine, hide, 0)
    _hide(engine, "account", 1)
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=6)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    assert _shown(engine, user_id) == []


async def test_a_late_reconnection_keeps_when_an_undated_transaction_was_first_seen(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    undated = make_transaction("UNDATED", None)
    # Unlike the bank fixture's filter, providers return undated transactions whatever the window.
    original = bank.fetch

    async def fetch(self, start, end=None):
        result = await original(self, start, end)
        if self.credentials["token"] == "second":
            return replace(result, transactions=[*result.transactions, undated])
        return result

    bank.fetch = fetch
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=19)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    with Session(engine) as session:
        row = session.scalars(select(Transaction).where(Transaction.external_id == "UNDATED")).one()
        assert (row.first_seen_at, row.occurred_at) == (NOW, NOW)


async def test_checking_a_healthy_link_does_not_double_its_requests(sync_service, user_id, bank, frozen_now):
    sync_service._cooldown = timedelta(hours=1)
    await sync_service.connect(user_id, "fake", "first")
    await sync_service.connect(user_id, "fake", "second")
    bank.fetched.clear()

    for hour in range(1, 24):
        frozen_now.value = NOW + timedelta(hours=hour)
        await sync_service.sync_user(user_id)

    assert (bank.fetched.count("first"), bank.fetched.count("second")) == (23, 23)


async def test_a_reconnection_whose_first_sync_failed_is_recognised_later(sync_service, engine, user_id, bank):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures.update(first=REVOKED, second=ProviderUnavailableError("Down."))
    await sync_service.connect(user_id, "fake", "second")
    del bank.failures["second"]
    with Session(engine) as session:
        new_id = session.scalars(select(Link.id).order_by(Link.id.desc())).first()
    assert new_id is not None

    await sync_service.sync_link(new_id)

    assert _transactions(engine) == ["NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']


async def test_a_revoked_link_that_could_not_be_checked_is_checked_again(
    sync_service, engine, user_id, bank, frozen_now
):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = ProviderUnavailableError("Down.")
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=6)

    await sync_service.sync_user(user_id)

    assert _transactions(engine) == ["NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']


async def test_a_delayed_account_on_the_new_link_keeps_pending_of_its_stored_namesake(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    stored = bank.result  # ACT-1 on CON-1.
    answers = {"first": stored, "second": stored}
    delayed: set[str] = set()  # Tokens whose older history can't be fetched.

    async def fetch(self, start, end=None):
        token = self.credentials["token"]
        if token in bank.failures:
            raise bank.failures[token]
        if token in delayed and start <= frozen_now.value - sync_module.INITIAL_HISTORY:
            raise ProviderUnavailableError("Busy.")
        return answers[token]

    bank.fetch = fetch
    await sync_service.connect(user_id, "fake", "first")
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        old_id, new_id = session.scalars(select(Link.id).order_by(Link.id)).all()

    frozen_now.value = NOW + timedelta(hours=1)
    answers["first"] = replace(stored, transactions=[*stored.transactions, make_transaction("PENDING", None)])
    await sync_service.sync_link(old_id)
    bank.failures["first"] = REVOKED

    # The new link now has ACT-1 only on another connection, and can't add it yet.
    answers["second"] = replace(
        stored,
        connections=[replace(stored.connections[0], id="CON-0")],
        accounts=[replace(stored.accounts[0], connection_id="CON-0")],
        transactions=[],
    )
    delayed.add("second")
    frozen_now.value = NOW + timedelta(hours=6)
    await sync_service.sync_link(new_id)

    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    with Session(engine) as session:
        assert "New accounts are added" in session.scalars(select(Link)).one().sync_issues[0]
    assert _transactions(engine) == ["NEW", "OLD", "PENDING"]


async def test_an_established_link_is_neither_replaced_nor_costs_extra_requests(
    sync_service, engine, user_id, bank, frozen_now
):
    await sync_service.connect(user_id, "fake", "first")
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(days=1)
    bank.fetched.clear()

    await sync_service.sync_user(user_id)

    assert sorted(bank.fetched) == ["first", "second"]
    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']


async def test_a_failing_check_does_not_fail_the_connection(sync_service, engine, user_id, bank, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(sync_service, "_links_sharing_accounts", fail)

    await sync_service.connect(user_id, "fake", "first")

    assert _transactions(engine) == ["NEW", "OLD"]
    assert "Could not check whether link" in caplog.text


async def test_history_the_old_link_missed_is_kept(sync_service, engine, user_id, bank, frozen_now, make_transaction):
    # ACT-2 silently dropped out of the old link's later syncs, which still succeeded.
    both = replace(bank.result, accounts=[*bank.result.accounts, replace(bank.result.accounts[0], id="ACT-2")])
    missed = replace(make_transaction("MISSED", NOW + timedelta(days=10)), account_id="ACT-2")
    bank.results["first"] = both
    await sync_service.connect(user_id, "fake", "first")
    bank.results["first"] = bank.result
    frozen_now.value = NOW + timedelta(days=40)
    await sync_service.sync_user(user_id)
    bank.failures["first"] = REVOKED
    bank.results["second"] = replace(both, transactions=[*both.transactions, missed])

    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["MISSED", "NEW", "OLD"]


async def test_a_working_link_is_not_moved_into_a_newer_revoked_one(sync_service, engine, user_id, bank, frozen_now):
    await sync_service.connect(user_id, "fake", "first")
    frozen_now.value = NOW + timedelta(hours=10)
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["second"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=16)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']


async def test_only_the_last_synced_of_several_revoked_links_is_continued(
    sync_service, engine, user_id, bank, frozen_now
):
    for hours, token in enumerate(["first", "second"]):
        frozen_now.value = NOW + timedelta(hours=hours)
        await sync_service.connect(user_id, "fake", token)
    bank.failures.update(first=REVOKED, second=REVOKED)
    frozen_now.value = NOW + timedelta(hours=2)

    await sync_service.connect(user_id, "fake", "third")

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "third"}']


@pytest.mark.parametrize("successor_works", [False, True])
@pytest.mark.parametrize("hide", ["account", "connection", "link"])
async def test_a_hidden_revoked_link_is_not_shown_again_next_to_its_successor(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, hide, successor_works
):
    # The first link was hidden once a second one replaced it, and both have history of their own.
    await sync_service.connect(user_id, "fake", "first")
    frozen_now.value = NOW + timedelta(days=30)
    await sync_service.connect(user_id, "fake", "second")
    _hide(engine, hide, 0)
    # Even if the hidden one synced last.
    frozen_now.value = NOW + timedelta(days=31)
    with Session(engine) as session:
        first_id = session.scalars(select(Link.id).order_by(Link.id)).first()
    assert first_id is not None
    await sync_service.sync_link(first_id)
    assert _shown(engine, user_id) == ["NEW"]
    bank.failures["first"] = REVOKED
    if not successor_works:
        bank.failures["second"] = REVOKED

    await sync_service.connect(user_id, "fake", "third")

    if successor_works:
        assert _tokens(engine, sync_service) == [f'{{"token": "{token}"}}' for token in ("first", "second", "third")]
        assert _shown(engine, user_id) == ["NEW", "NEW"]  # Connected twice, both working.
    else:
        assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "third"}']
        assert _shown(engine, user_id) == ["NEW"]


async def test_an_account_the_new_token_covers_only_later_gets_what_it_missed(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    only_first = bank.result
    bank.results["first"] = _with_second_account(only_first)
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    frozen_now.value = NOW + timedelta(days=40)
    await sync_service.connect(user_id, "fake", "second")
    assert _tokens(engine, sync_service) == ['{"token": "second"}']

    # Dated before the usual window of a later sync.
    missed = make_transaction("MISSED", NOW + timedelta(days=10))
    bank.results["second"] = _with_second_account(only_first, missed)
    original = bank.fetch
    starts = []

    async def fetch(self, start, end=None):
        starts.append(start)
        if len(starts) == 2:
            raise ProviderUnavailableError("Down.")
        return await original(self, start, end)

    bank.fetch = fetch
    frozen_now.value = NOW + timedelta(days=41)
    await sync_service.sync_user(user_id)
    assert _transactions(engine) == ["NEW", "OLD"]  # The request for its history failed, so it is tried again.

    frozen_now.value = NOW + timedelta(days=42)
    await sync_service.sync_user(user_id)
    assert _transactions(engine) == ["MISSED", "NEW", "OLD"]
    assert len(starts) == 4

    frozen_now.value = NOW + timedelta(days=43)
    await sync_service.sync_user(user_id)
    assert len(starts) == 5  # Only once.


async def test_an_account_missing_from_two_tokens_in_a_row_still_gets_what_it_missed(
    sync_service, engine, user_id, bank, frozen_now, make_transaction
):
    only_first = bank.result
    bank.results["first"] = _with_second_account(only_first)
    await sync_service.connect(user_id, "fake", "first")
    # The second link can't be merged at first, so the third is merged into it and that into the first.
    bank.failures["first"] = ProviderUnavailableError("Down.")
    bank.results["second"] = _with_second_account(only_first)
    frozen_now.value = NOW + timedelta(days=40)
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["second"] = REVOKED
    frozen_now.value += timedelta(hours=1)
    await sync_service.connect(user_id, "fake", "third")
    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "third"}']
    bank.failures["first"] = REVOKED
    frozen_now.value += timedelta(hours=6)
    await sync_service.sync_user(user_id)
    assert _tokens(engine, sync_service) == ['{"token": "third"}']

    bank.results["third"] = _with_second_account(only_first, make_transaction("MISSED", NOW + timedelta(days=10)))
    frozen_now.value += timedelta(days=1)
    await sync_service.sync_user(user_id)

    assert _transactions(engine) == ["MISSED", "NEW", "OLD"]
