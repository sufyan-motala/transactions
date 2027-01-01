"""A provider can give a bank a new connection id, as SimpleFIN servers do when they move from protocol v1 to v2."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import AuthenticationError, FetchIssue, FetchResult, ProviderUnavailableError
from transactions_core import models as core
from transactions_web import queries
from transactions_web import sync as sync_module
from transactions_web.models import Account, Connection, Link, Transaction

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
MONTH = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC), ZoneInfo("UTC"))


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    monkeypatch.setattr(sync_module, "utcnow", lambda: NOW)


@pytest.fixture
def before(make_result, make_transaction) -> FetchResult:
    result = make_result([make_transaction("T1", NOW - timedelta(days=2), amount="-20.00")])
    return replace(
        result,
        connections=[replace(result.connections[0], id="BANK", institution_id="BANK")],
        accounts=[replace(account, connection_id="BANK") for account in result.accounts],
        transactions=[replace(transaction, connection_id="BANK") for transaction in result.transactions],
    )


def _moved(result: FetchResult, connection_id: str = "CON-NEW") -> FetchResult:
    """The same data under another connection id."""
    return replace(
        result,
        connections=[core.Connection(id=connection_id, name="Big Bank - Sam", institution_id="BANK")],
        accounts=[replace(account, connection_id=connection_id) for account in result.accounts],
        transactions=[replace(transaction, connection_id=connection_id) for transaction in result.transactions],
    )


def _stored(engine) -> list[tuple[str, str, bool, bool]]:
    """Every (connection id, account id, connection hidden, account hidden)."""
    with Session(engine) as session:
        rows = session.execute(
            select(Connection.external_id, Account.external_id, Connection.hidden, Account.hidden)
            .outerjoin(Account, Account.connection_id == Connection.id)
            .order_by(Connection.external_id, Account.external_id)
        )
        return [(connection, account, above, own) for connection, account, above, own in rows]


async def _connect(service, engine, user_id) -> int:
    await service.connect(user_id, "fake", "token")
    with Session(engine) as session:
        return session.scalars(select(Link.id)).one()


async def test_an_account_under_a_new_connection_id_is_not_stored_twice(
    sync_service, engine, user_id, fake_provider, before, make_transaction
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        account_id = session.scalars(select(Account.id)).one()

    later = replace(before, transactions=[*before.transactions, make_transaction("T2", NOW, amount="-1.00")])
    fake_provider.result = _moved(later)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", False, False)]
    with Session(engine) as session:
        assert session.scalars(select(Account.id)).one() == account_id
        assert session.scalars(select(Connection.name)).one() == "Big Bank - Sam"
        assert sorted(session.scalars(select(Transaction.external_id))) == ["T1", "T2"]
        assert queries.spent_by_month(session, user_id, *MONTH) == {"October 2026": {"CAD": Decimal("21.00")}}
        assert session.scalars(select(Link.last_sync_error)).one() is None


@pytest.mark.parametrize("hidden", [Connection, Account])
async def test_what_was_hidden_stays_hidden(sync_service, engine, user_id, fake_provider, before, hidden):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(hidden)).one().hidden = True
        session.commit()

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", hidden is Connection, hidden is Account)]


async def test_one_connection_split_into_two(sync_service, engine, user_id, fake_provider, before):
    """Protocol v1 names only the bank, so two logins there were one connection."""
    second = replace(before.accounts[0], id="ACT-2", name="Savings")
    fake_provider.result = replace(before, accounts=[*before.accounts, second])
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    fake_provider.result = replace(
        after,
        connections=[*after.connections, core.Connection(id="CON-NEW-2", name="Big Bank - Kim", institution_id="BANK")],
        accounts=[*after.accounts, replace(second, connection_id="CON-NEW-2")],
    )
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", False, False), ("CON-NEW-2", "ACT-2", False, False)]


async def test_an_account_the_provider_no_longer_returns_keeps_its_connection(
    sync_service, engine, user_id, fake_provider, before
):
    closed = replace(before.accounts[0], id="ACT-CLOSED", name="Closed")
    fake_provider.result = replace(before, accounts=[*before.accounts, closed])
    link_id = await _connect(sync_service, engine, user_id)

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("BANK", "ACT-CLOSED", False, False), ("CON-NEW", "ACT-1", False, False)]


@pytest.mark.parametrize(
    "difference", ["listed", "has an issue", "other name", "other currency", "other bank", "ambiguous"]
)
async def test_accounts_that_may_be_different_stay_apart(
    sync_service, engine, user_id, fake_provider, before, difference
):
    """Account ids need only be unique within a connection."""
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    if difference == "listed":
        after = replace(after, connections=[*before.connections, *after.connections])
    elif difference == "has an issue":
        after = replace(after, issues=[FetchIssue("con.auth", "Sign in again.", connection_id="BANK")])
    elif difference == "other name":
        others = [replace(after.transactions[0], amount=Decimal("-3.00"))]  # The same id, but not the same.
        after = replace(after, accounts=[replace(after.accounts[0], name="Visa")], transactions=others)
    elif difference == "other currency":
        after = replace(after, accounts=[replace(after.accounts[0], currency="USD")])
    elif difference == "other bank":
        after = replace(after, connections=[replace(after.connections[0], institution_id="OTHER")])
    else:
        twin = replace(after.connections[0], id="CON-NEW-2")
        after = replace(
            after,
            connections=[*after.connections, twin],
            accounts=[*after.accounts, replace(after.accounts[0], connection_id=twin.id)],
        )
    fake_provider.result = after
    await sync_service.sync_link(link_id)

    assert ("BANK", "ACT-1", False, False) in _stored(engine)
    assert ("CON-NEW", "ACT-1", False, False) in _stored(engine)


@pytest.mark.parametrize(
    ("old_id", "old_url", "new_url", "same"),
    [
        ("bank.example", "bank.example", "https://www.bank.example/login", True),
        ("bank.example", "https://online.bank.example", "https://bank.example", True),
        ("ORG-1", "https://Bank.example", "https://bank.example", True),
        ("bank.example", "https://bank.example", "https://other.example", False),
        ("ORG-1", "https://[bad", "https://[bad", False),
        ("ORG-1", None, None, False),
        ("bank.example", "bank.example/" + "a" * 2100, "https://bank.example/other", False),
    ],
)
async def test_without_a_shared_institution_id_its_host_must_match(
    sync_service, engine, user_id, fake_provider, before, old_id, old_url, new_url, same
):
    old = _moved(before, old_id)
    bank = replace(old.connections[0], institution_id=old_id, institution_url=old_url)
    fake_provider.result = replace(old, connections=[bank])
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    bank = replace(after.connections[0], institution_id="INST-1", institution_url=new_url)
    fake_provider.result = replace(after, connections=[bank])
    await sync_service.sync_link(link_id)

    assert [row[0] for row in _stored(engine)] == (["CON-NEW"] if same else sorted([old_id, "CON-NEW"]))


@pytest.mark.parametrize("hidden", ["BANK", "bank.example"])
async def test_two_connections_joined_into_one_show_only_what_was_shown(
    sync_service, engine, user_id, fake_provider, before, hidden
):
    host = "bank.example"
    second = replace(before.accounts[0], id="ACT-2", connection_id=host, name="Visa")
    fake_provider.result = replace(
        before,
        connections=[*before.connections, replace(before.connections[0], id=host, institution_id=host)],
        accounts=[*before.accounts, second],
    )
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == hidden)).one().hidden = True
        session.commit()

    after = _moved(before)
    fake_provider.result = replace(
        after,
        connections=[replace(after.connections[0], institution_url="https://bank.example")],
        accounts=[*after.accounts, replace(second, connection_id="CON-NEW")],
    )
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [
        ("CON-NEW", "ACT-1", False, hidden == "BANK"),
        ("CON-NEW", "ACT-2", False, hidden == host),
    ]


async def test_another_login_at_the_same_bank_is_not_taken_for_the_old_one(
    sync_service, engine, user_id, fake_provider, before
):
    """With real connection ids, one login gone and another added may hold accounts with the same id."""
    fake_provider.result = _moved(before, "CON-SAM")
    link_id = await _connect(sync_service, engine, user_id)

    fake_provider.result = _moved(before, "CON-KIM")
    await sync_service.sync_link(link_id)

    assert [row[0] for row in _stored(engine)] == ["CON-KIM", "CON-SAM"]


async def test_a_moved_account_is_fetched_again_from_the_start_once(
    sync_service, engine, user_id, fake_provider, before
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    fake_provider.fetch_starts.clear()

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts == [NOW - sync_module.OVERLAP, NOW - sync_module.INITIAL_HISTORY]

    fake_provider.fetch_starts.clear()
    await sync_service.sync_link(link_id)
    assert fake_provider.fetch_starts == [NOW - sync_module.OVERLAP]


async def test_a_shown_account_that_moves_late_to_a_hidden_connection_stays_shown(
    sync_service, engine, user_id, fake_provider, before
):
    """What was hidden there stays hidden."""
    late = replace(before.accounts[0], id="ACT-2", name="Savings")
    fake_provider.result = replace(before, accounts=[*before.accounts, late])
    link_id = await _connect(sync_service, engine, user_id)
    fake_provider.result = after = _moved(before)
    await sync_service.sync_link(link_id)
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "CON-NEW")).one().hidden = True
        session.commit()

    fake_provider.result = replace(after, accounts=[*after.accounts, replace(late, connection_id="CON-NEW")])
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", False, True), ("CON-NEW", "ACT-2", False, False)]


async def test_a_bank_hidden_while_its_accounts_wait_for_history_stays_hidden(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)

    async def fetch(self, start, end=None):
        if start == NOW - sync_module.INITIAL_HISTORY:
            raise ProviderUnavailableError("Down.")
        return _moved(before)

    with monkeypatch.context() as patch:
        patch.setattr(fake_provider, "fetch", fetch)
        await sync_service.sync_link(link_id)
    assert _stored(engine) == [("BANK", "ACT-1", False, False), ("CON-NEW", None, False, None)]
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "CON-NEW")).one().hidden = True
        session.commit()

    fake_provider.result = _moved(before)
    await sync_service.sync_link(link_id)

    assert _stored(engine) == [("CON-NEW", "ACT-1", True, False)]


@pytest.mark.parametrize("late", [None, "CON-NEW", "listed", "issue", "CON-2", "shown first"])
async def test_a_hidden_connection_joined_into_a_hidden_empty_one_stays_hidden_when_that_is_shown(
    sync_service, engine, user_id, fake_provider, before, monkeypatch, late
):
    """Also if its account moves a sync later than the shown one. Until it joins, it keeps its own setting."""
    host = "bank.example"
    second = replace(before.accounts[0], id="ACT-2", connection_id=host, name="Visa")
    fake_provider.result = replace(
        before,
        connections=[*before.connections, replace(before.connections[0], id=host, institution_id=host)],
        accounts=[*before.accounts, second],
    )
    link_id = await _connect(sync_service, engine, user_id)

    after = _moved(before)
    after = replace(
        after,
        connections=[replace(after.connections[0], institution_url="https://bank.example")],
        accounts=[*after.accounts, replace(second, connection_id="CON-NEW")],
    )

    async def fetch(self, start, end=None):
        if start == NOW - sync_module.INITIAL_HISTORY:
            raise ProviderUnavailableError("Down.")
        return after

    with monkeypatch.context() as patch:
        patch.setattr(fake_provider, "fetch", fetch)
        await sync_service.sync_link(link_id)
    assert ("CON-NEW", None, False, None) in _stored(engine)
    with Session(engine) as session:
        for connection in session.scalars(select(Connection).where(Connection.external_id.in_(["BANK", "CON-NEW"]))):
            connection.hidden = True
        session.commit()

    if late is None:
        fake_provider.result = after
        await sync_service.sync_link(link_id)
        # Showing CON-NEW again shows only what bank.example showed.
        assert _stored(engine) == [("CON-NEW", "ACT-1", True, True), ("CON-NEW", "ACT-2", True, False)]
        return

    partial = replace(after, accounts=after.accounts[1:], transactions=[])
    if late == "listed":
        partial = replace(partial, connections=[*after.connections, before.connections[0]])
    elif late == "issue":
        partial = replace(partial, issues=[FetchIssue("con.auth", "Bank needs attention.", connection_id="BANK")])
    fake_provider.result = partial
    await sync_service.sync_link(link_id)
    # All is still hidden, and showing BANK again shows its account.
    assert _stored(engine) == [("BANK", "ACT-1", True, False), ("CON-NEW", "ACT-2", False, True)]
    if late in ("CON-NEW", "listed", "issue"):
        fake_provider.result = after
        await sync_service.sync_link(link_id)
        assert _stored(engine) == [("CON-NEW", "ACT-1", False, True), ("CON-NEW", "ACT-2", False, True)]
    elif late == "CON-2":
        fake_provider.result = replace(
            after,
            connections=[*after.connections, replace(after.connections[0], id="CON-2")],
            accounts=[replace(after.accounts[0], connection_id="CON-2"), after.accounts[1]],
            transactions=[replace(transaction, connection_id="CON-2") for transaction in after.transactions],
        )
        await sync_service.sync_link(link_id)
        # Showing CON-2 again shows its account.
        assert _stored(engine) == [("CON-2", "ACT-1", True, False), ("CON-NEW", "ACT-2", False, True)]
    else:
        with Session(engine) as session:
            session.scalars(select(Connection).where(Connection.external_id == "BANK")).one().hidden = False
            session.commit()
        fake_provider.result = after
        await sync_service.sync_link(link_id)
        assert _stored(engine) == [("CON-NEW", "ACT-1", False, False), ("CON-NEW", "ACT-2", False, True)]


async def test_a_hidden_connection_whose_accounts_move_one_by_one_is_shown_whole_again(
    sync_service, engine, user_id, fake_provider, before
):
    late = replace(before.accounts[0], id="ACT-2", name="Savings")
    fake_provider.result = replace(before, accounts=[*before.accounts, late])
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(Connection)).one().hidden = True
        session.commit()

    fake_provider.result = after = _moved(before)
    await sync_service.sync_link(link_id)
    assert _stored(engine) == [("BANK", "ACT-2", True, False), ("CON-NEW", "ACT-1", True, False)]
    fake_provider.result = replace(after, accounts=[*after.accounts, replace(late, connection_id="CON-NEW")])
    await sync_service.sync_link(link_id)

    # Showing CON-NEW again shows both.
    assert _stored(engine) == [("CON-NEW", "ACT-1", True, False), ("CON-NEW", "ACT-2", True, False)]


async def test_reconnecting_does_not_merge_a_bank_the_new_token_lacks(
    sync_service, engine, user_id, fake_provider, before, monkeypatch, make_transaction
):
    """The new token reaches another bank whose account has the same id, name and currency."""
    shared = core.Connection(id="CON-2", name="Shared Bank", institution_id="SHARED")
    visa = replace(before.accounts[0], id="ACT-2", connection_id="CON-2", name="Visa")
    other = _moved(replace(before, transactions=[make_transaction("T1", NOW, amount="-3.00")]))
    other = replace(other, connections=[replace(other.connections[0], institution_id="OTHER")])
    answers = {
        "token": replace(before, connections=[*before.connections, shared], accounts=[*before.accounts, visa]),
        "second": replace(other, connections=[*other.connections, shared], accounts=[*other.accounts, visa]),
    }
    revoked = False

    async def fetch(self, start, end=None):
        if revoked and self.credentials["token"] == "token":
            raise AuthenticationError("Access was revoked.")
        return answers[self.credentials["token"]]

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await _connect(sync_service, engine, user_id)
    revoked = True
    await sync_service.connect(user_id, "fake", "second")

    with Session(engine) as session:
        assert len(session.scalars(select(Link)).all()) == 1
        rows = session.execute(
            select(Connection.external_id, Transaction.amount)
            .join(Account, Account.connection_id == Connection.id)
            .join(Transaction, Transaction.account_id == Account.id)
            .order_by(Connection.external_id)
        ).all()
    assert [tuple(row) for row in rows] == [("BANK", Decimal("-20.00")), ("CON-NEW", Decimal("-3.00"))]


async def test_reconnecting_a_revoked_link_when_one_of_its_banks_moved(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    """The hidden bank moved; the other, unchanged, shows that both links reach the same accounts."""
    other = replace(before.accounts[0], id="ACT-2", connection_id="CON-2", name="Visa")
    other_bank = core.Connection(id="CON-2", name="Other Bank")
    first = replace(before, connections=[*before.connections, other_bank], accounts=[*before.accounts, other])
    after = _moved(before)
    second = replace(after, connections=[*after.connections, other_bank], accounts=[*after.accounts, other])

    fake_provider.result = first
    link_id = await _connect(sync_service, engine, user_id)
    with Session(engine) as session:
        session.scalars(select(Connection).where(Connection.external_id == "BANK")).one().hidden = True
        session.commit()

    async def fetch(self, start, end=None):
        if self.credentials["token"] == "token":
            raise AuthenticationError("Access was revoked.")
        return second

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.connect(user_id, "fake", "second")

    with Session(engine) as session:
        assert session.scalars(select(Link.id)).all() == [link_id]
    assert _stored(engine) == [("CON-2", "ACT-2", False, False), ("CON-NEW", "ACT-1", True, False)]


def _revoke_first_token(monkeypatch, provider, answer: FetchResult) -> None:
    async def fetch(self, start, end=None):
        if self.credentials["token"] == "token":
            raise AuthenticationError("Access was revoked.")
        return answer

    monkeypatch.setattr(provider, "fetch", fetch)


@pytest.mark.parametrize("hidden", [None, Connection, Account])
async def test_reconnecting_a_revoked_link_when_all_its_banks_moved(
    sync_service, engine, user_id, fake_provider, before, monkeypatch, hidden
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)
    if hidden:
        with Session(engine) as session:
            session.scalars(select(hidden)).one().hidden = True
            session.commit()

    _revoke_first_token(monkeypatch, fake_provider, _moved(before))
    await sync_service.connect(user_id, "fake", "second")

    assert _stored(engine) == [("CON-NEW", "ACT-1", hidden is Connection, hidden is Account)]
    with Session(engine) as session:
        assert session.scalars(select(Link.id)).all() == [link_id]
        assert len(session.scalars(select(Transaction)).all()) == 1
        spent = {} if hidden else {"October 2026": {"CAD": Decimal("20.00")}}
        assert queries.spent_by_month(session, user_id, *MONTH) == spent


@pytest.mark.parametrize("difference", ["name", "currency", "institution"])
async def test_a_revoked_link_to_an_account_that_may_be_different_is_not_continued(
    sync_service, engine, user_id, fake_provider, before, monkeypatch, difference
):
    fake_provider.result = before
    await _connect(sync_service, engine, user_id)

    after = _moved(before)
    if difference == "institution":
        after = replace(after, connections=[replace(after.connections[0], institution_id="OTHER")])
    else:
        after = replace(after, accounts=[replace(after.accounts[0], **{difference: "USD"})])
    if difference == "name":
        after = replace(after, transactions=[])
    _revoke_first_token(monkeypatch, fake_provider, after)
    await sync_service.connect(user_id, "fake", "second")

    with Session(engine) as session:
        assert len(session.scalars(select(Link)).all()) == 2


async def test_a_working_link_is_kept_when_a_new_one_has_its_bank_under_another_id(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    fake_provider.result = before
    await _connect(sync_service, engine, user_id)

    async def fetch(self, start, end=None):
        return before if self.credentials["token"] == "token" else _moved(before)

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    await sync_service.connect(user_id, "fake", "second")

    assert [row[0] for row in _stored(engine)] == ["BANK", "CON-NEW"]


async def test_a_moved_bank_that_still_has_a_problem_under_its_old_id_is_followed_once_it_clears(
    sync_service, engine, user_id, fake_provider, before, monkeypatch
):
    fake_provider.result = before
    link_id = await _connect(sync_service, engine, user_id)

    issue = FetchIssue("con.auth", "Bank needs attention.", connection_id="BANK")
    _revoke_first_token(monkeypatch, fake_provider, replace(_moved(before), issues=[issue]))
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        new_id = session.scalars(select(Link.id).where(Link.id != link_id)).one()  # Both are kept.

    _revoke_first_token(monkeypatch, fake_provider, _moved(before))
    await sync_service.sync_link(link_id)  # Records that its access was revoked.
    await sync_service.sync_link(new_id)

    assert [row[0] for row in _stored(engine)] == ["CON-NEW"]


@pytest.mark.parametrize("hidden", [Link, Connection, Account])
async def test_a_hidden_moved_link_is_not_continued_if_another_shows_the_account(
    sync_service, engine, user_id, fake_provider, before, monkeypatch, hidden
):
    answers: dict[str, FetchResult | None] = {"token": before, "second": _moved(before), "third": _moved(before)}

    async def fetch(self, start, end=None):
        if (answer := answers[self.credentials["token"]]) is None:
            raise AuthenticationError("Access was revoked.")
        return answer

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    hidden_id = await _connect(sync_service, engine, user_id)
    await sync_service.connect(user_id, "fake", "second")
    with Session(engine) as session:
        shown_id = session.scalars(select(Link.id).where(Link.id != hidden_id)).one()
        rows = {Link: Link.id == hidden_id, Connection: Connection.link_id == hidden_id}
        if hidden is Account:
            row = session.scalars(select(Account).join(Connection).where(rows[Connection])).one()
        else:
            row = session.scalars(select(hidden).where(rows[hidden])).one()
        row.hidden = True
        # Last synced first, so the hidden link would be tried before the shown one.
        session.get_one(Link, shown_id).last_synced_at = NOW - timedelta(hours=1)
        session.commit()

    answers["token"] = answers["second"] = None
    await sync_service.connect(user_id, "fake", "third")

    with Session(engine) as session:
        tokens = {
            link.id: sync_service._encryptor.decrypt(link.encrypted_credentials)
            for link in session.scalars(select(Link))
        }
        assert tokens == {hidden_id: '{"token": "token"}', shown_id: '{"token": "third"}'}
        assert queries.spent_by_month(session, user_id, *MONTH) == {"October 2026": {"CAD": Decimal("20.00")}}
