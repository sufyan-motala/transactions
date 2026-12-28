"""`finance view` says which currency each amount is in."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from transactions_cli.main import app


@pytest.fixture
def two_currencies(runner, fake_provider, monkeypatch):
    """A CAD and a JPY account sharing an ID under different connections, and a transaction with no account."""
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch

    async def fetch_two(self, start, end=None):
        result = await fetch(self, start, end)
        account, transaction = result.accounts[0], result.transactions[0]
        return replace(
            result,
            accounts=[account, replace(account, connection_id="CON-2", currency="JPY")],
            transactions=[
                transaction,
                replace(transaction, id="T-JPY", connection_id="CON-2", amount=Decimal("-1200")),
                replace(transaction, id="T-ORPHAN", account_id="ACT-GONE", amount=Decimal("-7.00")),
            ],
        )

    monkeypatch.setattr(fake_provider, "fetch", fetch_two)


def test_view_json_rows_carry_their_account_currency(runner, two_currencies):
    result = runner.invoke(app, ["view", "--json"])

    assert result.exit_code == 0, result.output
    rows = {row["id"]: row for row in json.loads(result.stdout)["transactions"]}
    assert {key: row["currency"] for key, row in rows.items()} == {"T1": "CAD", "T-JPY": "JPY", "T-ORPHAN": None}
    assert rows["T1"]["amount"] == "-33.29"


def test_view_table_shows_each_currency(runner, two_currencies):
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 0, result.output
    assert "-33.29 CAD" in result.stdout
    assert "-1,200 JPY" in result.stdout
    assert "-7.00" in result.stdout


@pytest.mark.parametrize("currency", ["[/x]", "XY\\"])
def test_view_table_shows_a_custom_currency_literally(runner, fake_provider, monkeypatch, currency):
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch

    async def fetch_custom(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(result, accounts=[replace(account, currency=currency) for account in result.accounts])

    monkeypatch.setattr(fake_provider, "fetch", fetch_custom)
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 0, result.output
    assert f"-33.29 {currency}" in result.stdout


def test_view_table_never_truncates_a_long_currency(runner, fake_provider, monkeypatch):
    """Custom SimpleFIN currencies are URLs; cutting them off makes two of them look alike."""
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch
    currency = "https://www.example.com/flower-bucks"

    async def fetch_custom(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(result, accounts=[replace(account, currency=currency) for account in result.accounts])

    monkeypatch.setattr(fake_provider, "fetch", fetch_custom)
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 0, result.output
    assert "\u2026" not in result.stdout
    # The amount is the last column: rejoin its wrapped lines.
    cells = [line.split("\u2502")[-2].strip() for line in result.stdout.splitlines() if line.startswith("\u2502")]
    assert currency in "".join(cells)


def test_accounts_table_never_truncates_a_long_currency(runner, fake_provider, monkeypatch):
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch
    currency = "https://www.example.com/flower-bucks"

    async def fetch_custom(self, start, end=None):
        result = await fetch(self, start, end)
        account = replace(result.accounts[0], currency=currency, available_balance=Decimal("1400.25"))
        return replace(result, accounts=[account])

    monkeypatch.setattr(fake_provider, "fetch", fetch_custom)
    result = runner.invoke(app, ["accounts"])

    assert result.exit_code == 0, result.output
    # Balance and Available are the last two columns: rejoin each one's wrapped lines.
    rows = [line.split("\u2502") for line in result.stdout.splitlines() if line.startswith("\u2502")]
    balance, available = ("".join(row[column].strip() for row in rows) for column in (-3, -2))
    assert currency in balance
    assert currency in available
