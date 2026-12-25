"""Reconnecting after access was revoked, which is what the sync error tells the user to do."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchResult, ProviderUnavailableError
from transactions_core.providers.registry import PROVIDERS
from transactions_core.security import Encryptor
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Link, Transaction, User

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


async def test_a_failed_sync_after_reconnecting_keeps_the_history(sync_service, engine, user_id, bank, monkeypatch):
    await sync_service.connect(user_id, "fake", "first")
    bank.failures["first"] = REVOKED
    move = sync_service._move_credentials

    def move_then_fail(*args):
        bank.failures["second"] = ProviderUnavailableError("Down.")
        return move(*args)

    monkeypatch.setattr(sync_service, "_move_credentials", move_then_fail)
    await sync_service.connect(user_id, "fake", "second")

    assert _transactions(engine) == ["NEW", "OLD"]
    assert _tokens(engine, sync_service) == ['{"token": "second"}']
    with Session(engine) as session:
        assert session.scalars(select(Link.last_sync_error)).one() == "Down."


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


@pytest.mark.parametrize("followup_fails", [False, True])
async def test_history_the_old_link_missed_is_kept(
    sync_service, engine, user_id, bank, frozen_now, make_transaction, monkeypatch, followup_fails
):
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
    if followup_fails:
        move = sync_service._move_credentials

        def move_then_fail(*args):
            bank.failures["second"] = ProviderUnavailableError("Down.")
            return move(*args)

        monkeypatch.setattr(sync_service, "_move_credentials", move_then_fail)

    await sync_service.connect(user_id, "fake", "second")
    if followup_fails:
        del bank.failures["second"]
        frozen_now.value += timedelta(hours=6)
        await sync_service.sync_user(user_id)

    assert _transactions(engine) == ["MISSED", "NEW", "OLD"]


async def test_a_working_link_is_not_moved_into_a_newer_revoked_one(sync_service, engine, user_id, bank, frozen_now):
    await sync_service.connect(user_id, "fake", "first")
    frozen_now.value = NOW + timedelta(hours=10)
    await sync_service.connect(user_id, "fake", "second")
    bank.failures["second"] = REVOKED
    frozen_now.value = NOW + timedelta(hours=16)

    await sync_service.sync_user(user_id)

    assert _tokens(engine, sync_service) == ['{"token": "first"}', '{"token": "second"}']


async def test_only_the_oldest_of_several_revoked_links_is_continued(sync_service, engine, user_id, bank, frozen_now):
    for hours, token in enumerate(["first", "second"]):
        frozen_now.value = NOW + timedelta(hours=hours)
        await sync_service.connect(user_id, "fake", token)
    bank.failures.update(first=REVOKED, second=REVOKED)
    frozen_now.value = NOW + timedelta(hours=2)

    await sync_service.connect(user_id, "fake", "third")

    assert _tokens(engine, sync_service) == ['{"token": "third"}', '{"token": "second"}']
