"""Cross-user authorization: one user must not read or change another user's data by id."""

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.models import Account, Connection, Link, Transaction

ALICE_DAY = datetime(2026, 10, 15, 12, tzinfo=UTC)


@dataclass(frozen=True)
class AliceData:
    link_id: int
    connection_id: int
    account_id: int
    transaction_id: int


def _ids(client) -> AliceData:
    with Session(client.app.state.engine) as session:
        link, connection, account, transaction = session.execute(
            select(Link, Connection, Account, Transaction)
            .join(Connection, Connection.link_id == Link.id)
            .join(Account, Account.connection_id == Connection.id)
            .join(Transaction, Transaction.account_id == Account.id)
        ).one()
        return AliceData(link.id, connection.id, account.id, transaction.id)


def _hidden_flags(client, data: AliceData) -> tuple[bool, bool, bool]:
    with Session(client.app.state.engine) as session:
        return (
            session.get_one(Link, data.link_id).hidden,
            session.get_one(Connection, data.connection_id).hidden,
            session.get_one(Account, data.account_id).hidden,
        )


@pytest.fixture
def alice(client, csrf, register, fake_provider, make_result, make_transaction) -> AliceData:
    """Alice connects one account with one transaction; then Bob is logged in instead."""
    register("alice")
    fake_provider.result = make_result([make_transaction("A1", ALICE_DAY, payee="Alice Payee")])
    client.post("/connect/fake", data={"token": "alice-token", "csrf_token": csrf()})
    data = _ids(client)

    fake_provider.result = make_result([])
    fake_provider.fetch_starts.clear()
    register("bob")
    return data


@pytest.mark.parametrize(
    "path",
    [
        "/links/{link_id}/delete",
        "/links/{link_id}/visibility",
        "/connections/{connection_id}/visibility",
        "/accounts/{account_id}/visibility",
    ],
)
@pytest.mark.parametrize("htmx", [False, True])
def test_other_users_resources_are_not_found(client, csrf, alice, path, htmx):
    headers = {"HX-Request": "true"} if htmx else {}

    response = client.post(path.format(**vars(alice)), data={"hidden": "true", "csrf_token": csrf()}, headers=headers)

    assert response.status_code == 404
    assert "Alice" not in response.text
    assert _hidden_flags(client, alice) == (False, False, False)


def test_other_users_link_survives_delete_attempt(client, csrf, alice):
    client.post(f"/links/{alice.link_id}/delete", data={"csrf_token": csrf()})

    with Session(client.app.state.engine) as session:
        assert session.get(Transaction, alice.transaction_id) is not None


def test_other_users_transaction_is_not_a_valid_cursor(
    client, csrf, fake_provider, make_result, make_transaction, alice
):
    # Bob has a transaction before and after Alice's. Paging from her transaction
    # would reveal its date by which of his rows come back.
    fake_provider.result = make_result(
        [
            make_transaction("B-OLD", datetime(2026, 9, 1, 12, tzinfo=UTC), payee="Bob Older"),
            make_transaction("B-NEW", datetime(2026, 11, 1, 12, tzinfo=UTC), payee="Bob Newer"),
        ]
    )
    client.post("/connect/fake", data={"token": "bob-token", "csrf_token": csrf()})

    response = client.get(f"/transactions?before={alice.transaction_id}", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "Bob Older" not in response.text
    assert "Bob Newer" not in response.text
    assert "Alice Payee" not in response.text
    assert "October 2026" not in response.text


def test_other_users_data_is_not_on_any_page(client, csrf, alice):
    pages = [
        client.get("/").text,
        client.get("/settings").text,
        client.post("/sync", headers={"X-CSRF-Token": csrf(), "HX-Request": "true"}).text,
    ]

    for page in pages:
        assert "Alice Payee" not in page
        assert "Big Bank" not in page
        assert "Chequing" not in page
        assert f"/links/{alice.link_id}/" not in page


def test_sync_only_touches_own_links(client, csrf, fake_provider, alice):
    client.post("/sync", headers={"X-CSRF-Token": csrf(), "HX-Request": "true"})

    # Bob has no links, so nothing is fetched on his behalf (or Alice's).
    assert fake_provider.fetch_starts == []
