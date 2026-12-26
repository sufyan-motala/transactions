import json
import stat
from dataclasses import replace

import pytest

from transactions_cli import config
from transactions_cli.main import app


@pytest.fixture
def configured(runner):
    result = runner.invoke(app, ["setup", "fake", "--token", "my-secret-token"])
    assert result.exit_code == 0, result.output


def test_setup_stores_encrypted_credentials_readable_only_by_owner(runner, configured):
    path = config.config_file()
    assert "my-secret-token" not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert config.load() == config.ProviderConfig(provider="fake", credentials={"token": "my-secret-token"})


def test_setup_reports_provider_errors(runner):
    result = runner.invoke(app, ["setup", "fake", "--token", "bad"])

    assert result.exit_code == 1
    assert "That setup token is not valid." in result.output
    assert not config.config_file().exists()


def test_setup_rejects_unknown_provider(runner):
    result = runner.invoke(app, ["setup", "nope", "--token", "x"])

    assert result.exit_code == 1
    assert "Unknown provider: nope" in result.output


def test_commands_require_setup(runner):
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert "No provider configured" in result.output


def test_view_prints_transactions_and_warnings(runner, configured, fake_provider):
    result = runner.invoke(app, ["view", "--days", "7"])

    assert result.exit_code == 0, result.output
    assert "Coffee [Shop]" in result.stdout
    assert "(pending)" in result.stdout
    assert "-33.29" in result.stdout
    assert "Reauthenticate with Big Bank" in result.stderr
    # Stored credentials are passed back to the provider.
    assert fake_provider.received_credentials == [{"token": "my-secret-token"}]


def test_view_json_keeps_amounts_exact(runner, configured):
    result = runner.invoke(app, ["view", "--json"])

    data = json.loads(result.stdout)
    pending, posted = data["transactions"]
    assert pending["id"] == "T2"
    assert posted["amount"] == "-33.29"
    assert posted["posted_at"] == "2026-10-15T00:00:00+00:00"
    assert data["issues"][0]["code"] == "con.auth"


@pytest.mark.parametrize(("command", "records"), [("accounts", "accounts"), ("view", "transactions")])
def test_json_prints_any_extra_a_provider_can_send(runner, configured, fake_provider, monkeypatch, command, records):
    # ``extra`` is whatever JSON the provider sent, where an integer has no size limit and Python reads NaN.
    extra = {"reference": 123456789012345678901234567890, "rate": float("nan"), "tags": ["é", {"max": float("inf")}]}
    fetch = fake_provider.fetch

    async def fetch_with_extra(self, *args, **kwargs):
        result = await fetch(self, *args, **kwargs)
        return replace(result, **{records: [replace(record, extra=extra) for record in getattr(result, records)]})

    monkeypatch.setattr(fake_provider, "fetch", fetch_with_extra)
    result = runner.invoke(app, [command, "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[records][0]["extra"] == {
        "reference": 123456789012345678901234567890,
        "rate": None,
        "tags": ["é", {"max": None}],
    }


@pytest.mark.parametrize(("command", "records"), [("accounts", "accounts"), ("view", "transactions")])
def test_json_prints_extra_nested_to_the_depth_limit(runner, configured, fake_provider, monkeypatch, command, records):
    # What a provider returns after cutting off absurd nesting: 64 levels, the innermost holding None.
    extra = {"deep": [None]}
    for _ in range(31):
        extra = {"deep": [extra]}
    fetch = fake_provider.fetch

    async def fetch_with_extra(self, *args, **kwargs):
        result = await fetch(self, *args, **kwargs)
        return replace(result, **{records: [replace(record, extra=extra) for record in getattr(result, records)]})

    monkeypatch.setattr(fake_provider, "fetch", fetch_with_extra)
    result = runner.invoke(app, [command, "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[records][0]["extra"] == extra


def test_accounts_prints_balances(runner, configured):
    result = runner.invoke(app, ["accounts"])

    assert result.exit_code == 0, result.output
    assert "Big Bank" in result.stdout
    assert "1,500.25 CAD" in result.stdout
    assert "1,400.00 CAD" in result.stdout


def _use_currency(fake_provider, monkeypatch, currency: str) -> None:
    fetch = fake_provider.fetch

    async def fetch_in_currency(self, *args, **kwargs):
        result = await fetch(self, *args, **kwargs)
        return replace(result, accounts=[replace(account, currency=currency) for account in result.accounts])

    monkeypatch.setattr(fake_provider, "fetch", fetch_in_currency)


@pytest.mark.parametrize(
    ("currency", "balance", "amount"), [("KWD", "1,500.250 KWD", "-33.290"), ("JPY", "1,500 JPY", "-33")]
)
def test_amounts_have_the_decimals_of_their_currency(
    runner, configured, fake_provider, monkeypatch, currency, balance, amount
):
    _use_currency(fake_provider, monkeypatch, currency)

    assert balance in runner.invoke(app, ["accounts"]).stdout
    assert amount in runner.invoke(app, ["view"]).stdout.split()


def test_a_custom_currency_is_not_read_as_markup(runner, configured, fake_provider, monkeypatch):
    _use_currency(fake_provider, monkeypatch, "[/x]")

    result = runner.invoke(app, ["accounts"])

    assert result.exit_code == 0, result.output
    assert "1,500.25 [/x]" in result.stdout


def test_accounts_json(runner, configured):
    data = json.loads(runner.invoke(app, ["accounts", "--json"]).stdout)

    assert data["connections"][0]["name"] == "Big Bank"
    assert data["accounts"][0]["balance"] == "1500.25"


def test_without_keyring_explains_how_to_use_an_environment_key(runner, unavailable_keyring):
    result = runner.invoke(app, ["setup", "fake", "--token", "token"])

    assert result.exit_code == 1
    assert config.KEY_ENV in result.output
    assert not config.config_file().exists()


def test_environment_key_replaces_keyring(runner, unavailable_keyring, monkeypatch):
    monkeypatch.setenv(config.KEY_ENV, "k" * 64)

    assert runner.invoke(app, ["setup", "fake", "--token", "token"]).exit_code == 0
    assert runner.invoke(app, ["view"]).exit_code == 0

    monkeypatch.setenv(config.KEY_ENV, "different-key-" * 4)
    result = runner.invoke(app, ["view"])
    assert result.exit_code == 1
    assert "could not be decrypted" in result.output


def test_environment_key_must_be_long_enough(runner, monkeypatch):
    monkeypatch.setenv(config.KEY_ENV, "short")

    result = runner.invoke(app, ["setup", "fake", "--token", "token"])

    assert result.exit_code == 1
    assert "at least 32" in result.output


def test_missing_keyring_key_asks_to_run_setup_again(runner, configured, isolated_config):
    isolated_config.passwords.clear()

    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert "missing from the system keyring" in result.output


def test_corrupt_config_is_reported(runner, configured):
    config.config_file().write_text("{not json")

    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert "is corrupt" in result.output


@pytest.mark.parametrize("env_key", [None, "too-short"])
def test_setup_keeps_the_one_time_token_when_credentials_cannot_be_stored(
    runner, unavailable_keyring, fake_provider, monkeypatch, env_key
):
    if env_key:
        monkeypatch.setenv(config.KEY_ENV, env_key)
    claimed = []

    async def claim(setup_token, client):
        claimed.append(setup_token)
        return {"token": setup_token}

    monkeypatch.setattr(fake_provider, "connect", claim)
    result = runner.invoke(app, ["setup", "fake", "--token", "one-time"])

    assert result.exit_code == 1
    assert config.KEY_ENV in result.output
    assert claimed == []
