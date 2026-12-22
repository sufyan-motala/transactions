import json

import pytest

from transactions_cli import config
from transactions_cli.main import app
from transactions_core import AuthenticationError, ProviderUnavailableError


@pytest.fixture
def configured(runner):
    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("command", [["view"], ["accounts"], ["view", "--json"], ["accounts", "--json"]])
def test_provider_failure_exits_nonzero_with_message_and_no_traceback(
    runner, configured, fake_provider, monkeypatch, command
):
    async def fail(self, start, end=None):
        raise AuthenticationError("Credentials were revoked.")

    monkeypatch.setattr(fake_provider, "fetch", fail)
    result = runner.invoke(app, command)

    assert result.exit_code == 1
    assert "Fetch failed" in result.output
    assert "Credentials were revoked." in result.output
    assert "Traceback" not in result.output


def test_unreachable_provider_is_reported(runner, configured, fake_provider, monkeypatch):
    async def fail(self, start, end=None):
        raise ProviderUnavailableError("Could not reach the server.")

    monkeypatch.setattr(fake_provider, "fetch", fail)
    result = runner.invoke(app, ["accounts"])

    assert result.exit_code == 1
    assert "Could not reach the server." in result.output


def test_stored_provider_that_no_longer_exists_is_a_configuration_error(runner, configured, monkeypatch):
    from transactions_core.providers.registry import PROVIDERS

    monkeypatch.delitem(PROVIDERS, "fake")
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert "Configuration error" in result.output


def test_error_messages_are_not_interpreted_as_rich_markup(runner, configured, fake_provider, monkeypatch):
    async def fail(self, start, end=None):
        raise ProviderUnavailableError("bad [bold]markup[/bold] [/nope]")

    monkeypatch.setattr(fake_provider, "fetch", fail)
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert "[bold]markup[/bold] [/nope]" in result.output


def test_view_json_keeps_decimals_exact_and_sorts_pending_first(runner, configured, fake_provider):
    result = runner.invoke(app, ["view", "--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [t["id"] for t in data["transactions"]] == ["T2", "T1"]
    assert data["transactions"][1]["amount"] == "-33.29"


def test_days_are_passed_through_to_the_provider_window(runner, configured, fake_provider, monkeypatch):
    seen = []
    original = fake_provider.fetch

    async def spy(self, start, end=None):
        seen.append(start)
        return await original(self, start, end)

    monkeypatch.setattr(fake_provider, "fetch", spy)
    runner.invoke(app, ["view", "--days", "7"])
    runner.invoke(app, ["accounts"])

    assert seen[0].tzinfo is not None
    assert (seen[1] - seen[0]).days in (6, 7)  # `accounts` fetches no history; `view` fetches 7 days
    assert seen[0] < seen[1]


def test_config_error_during_setup_save_is_reported(runner, monkeypatch):
    def boom(_):
        raise config.ConfigError("Cannot store the key.")

    monkeypatch.setattr(config, "save", boom)
    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])

    assert result.exit_code == 1
    assert "Setup failed" in result.output
    assert "Cannot store the key." in result.output


@pytest.mark.parametrize("days", ["36501", "800000", "1000000000"])
def test_view_rejects_days_beyond_the_limit_instead_of_crashing(runner, configured, days):
    result = runner.invoke(app, ["view", "--days", days])

    assert result.exit_code == 2, result.exception
    assert "36500" in result.output
