from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_core import Account, Connection, FetchResult, Transaction
from transactions_web import models

HTMX = {"HX-Request": "true"}
NOW = datetime(2026, 10, 20, tzinfo=UTC)
# Bank (connection) -> accounts
BANKS = {"Big Bank": ["Chequing", "Savings"], "Card Co": ["Visa"]}


def _two_bank_result() -> FetchResult:
    connections, accounts, transactions = [], [], []
    for bank, account_names in BANKS.items():
        connections.append(Connection(id=bank, name=bank))
        for name in account_names:
            accounts.append(
                Account(id=name, connection_id=bank, name=name, currency="CAD", balance=Decimal(1), balance_date=NOW)
            )
            transactions.append(
                Transaction(
                    id=f"T-{name}",
                    connection_id=bank,
                    account_id=name,
                    amount=Decimal("-1"),
                    description=f"Paid from {name}",
                    posted_at=NOW,
                )
            )
    return FetchResult(connections=connections, accounts=accounts, transactions=transactions, issues=[])


@pytest.fixture
def connected(client, csrf, register, fake_provider):
    register()
    fake_provider.result = _two_bank_result()
    client.post("/connect/fake", data={"token": "token", "csrf_token": csrf()})


def _id(client, model, name: str | None = None) -> int:
    with Session(client.app.state.engine) as session:
        statement = select(model.id)
        if name is not None:
            statement = statement.where(model.name == name)
        return session.scalars(statement).one()


def _toggle(client, csrf, path: str, hidden: bool, headers=None):
    return client.post(path, data={"hidden": str(hidden).lower(), "csrf_token": csrf()}, headers=headers)


def _visible_accounts(client) -> set[str]:
    page = client.get("/").text
    return {name for names in BANKS.values() for name in names if f"Paid from {name}" in page}


def test_everything_is_visible_by_default(client, connected):
    assert _visible_accounts(client) == {"Chequing", "Savings", "Visa"}


def test_hiding_an_account_hides_only_its_transactions(client, csrf, connected):
    _toggle(client, csrf, f"/accounts/{_id(client, models.Account, 'Savings')}/visibility", True)

    assert _visible_accounts(client) == {"Chequing", "Visa"}


def test_hiding_a_bank_hides_its_accounts(client, csrf, connected):
    _toggle(client, csrf, f"/connections/{_id(client, models.Connection, 'Big Bank')}/visibility", True)

    assert _visible_accounts(client) == {"Visa"}


def test_hiding_a_link_hides_everything_and_showing_it_restores_children(client, csrf, connected):
    link_path = f"/links/{_id(client, models.Link)}/visibility"
    _toggle(client, csrf, f"/accounts/{_id(client, models.Account, 'Visa')}/visibility", True)

    _toggle(client, csrf, link_path, True)
    assert _visible_accounts(client) == set()

    _toggle(client, csrf, link_path, False)
    # The individually hidden account stays hidden.
    assert _visible_accounts(client) == {"Chequing", "Savings"}


def test_htmx_toggle_returns_the_updated_card_with_children_locked(client, csrf, connected):
    response = _toggle(client, csrf, f"/links/{_id(client, models.Link)}/visibility", True, headers=HTMX)

    assert "<html" not in response.text
    assert 'class="link-card' in response.text
    assert "Hidden from the dashboard" in response.text
    switches = response.text.count('role="switch"')
    assert switches == 1 + len(BANKS) + sum(len(names) for names in BANKS.values())
    # Every child of the hidden link is locked off.
    assert response.text.count("disabled title=") == switches - 1
    assert 'aria-checked="true"' not in response.text


def test_toggle_without_htmx_redirects_to_settings(client, csrf, connected):
    response = client.post(
        f"/links/{_id(client, models.Link)}/visibility",
        data={"hidden": "true", "csrf_token": csrf()},
        follow_redirects=False,
    )

    assert response.headers["location"] == "/settings"


def test_cannot_change_another_users_items(client, csrf, connected, register):
    paths = [
        f"/links/{_id(client, models.Link)}/visibility",
        f"/connections/{_id(client, models.Connection, 'Card Co')}/visibility",
        f"/accounts/{_id(client, models.Account, 'Visa')}/visibility",
    ]
    register("mallory")

    for path in paths:
        assert _toggle(client, csrf, path, True).status_code == 404


def test_hidden_links_keep_syncing(client, csrf, connected, fake_provider):
    _toggle(client, csrf, f"/links/{_id(client, models.Link)}/visibility", True)

    client.post("/sync", headers={"X-CSRF-Token": csrf()})

    assert len(fake_provider.fetch_starts) == 2
