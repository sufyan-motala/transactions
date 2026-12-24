"""Pins CLI behaviour that mutation testing on 2026-12-17 showed was untested."""

import os
import stat
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from transactions_cli import config
from transactions_cli.main import _print_json, app
from transactions_core import Account, Connection, FetchResult, ProviderUnavailableError, Transaction


@pytest.fixture
def configured(runner):
    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])
    assert result.exit_code == 0, result.output


def _transaction(transaction_id: str, posted_at: datetime | None) -> Transaction:
    return Transaction(
        id=transaction_id,
        connection_id="CON-1",
        account_id="ACT-1",
        amount=Decimal("-1.00"),
        description=f"Payee {transaction_id}",
        posted_at=posted_at,
        pending=posted_at is None,
    )


def _recording_fetch(fake_provider, monkeypatch, transactions: list[Transaction] | None = None) -> list[datetime]:
    """Replaces the fake's fetch with one returning ``transactions`` and recording each start."""
    starts: list[datetime] = []

    async def fetch(self, start, end=None):
        starts.append(start)
        return FetchResult(
            connections=[Connection(id="CON-1", name="Big Bank")],
            accounts=[
                Account(
                    id="ACT-1",
                    connection_id="CON-1",
                    name="Chequing",
                    currency="CAD",
                    balance=Decimal("1"),
                    balance_date=datetime(2026, 10, 1, tzinfo=UTC),
                )
            ],
            transactions=transactions or [],
            issues=[],
        )

    monkeypatch.setattr(fake_provider, "fetch", fetch)
    return starts


def test_setup_confirms_the_connection(runner):
    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])

    assert result.exit_code == 0
    assert "Connected to Fake Bank." in result.stdout


def test_setup_again_replaces_the_existing_connection(runner, configured):
    result = runner.invoke(app, ["setup", "fake", "--token", "second"])

    assert result.exit_code == 0, result.output
    assert config.load().credentials == {"token": "second"}


def test_setup_creates_missing_config_directories(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "not" / "yet" / "there"))

    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])

    assert result.exit_code == 0, result.output
    assert config.load().credentials == {"token": "tok"}


def test_setup_tightens_permissions_of_an_existing_config_file(runner):
    path = config.config_file()
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    os.chmod(path, 0o644)

    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_an_environment_key_of_exactly_the_minimum_length_is_accepted(runner, monkeypatch):
    monkeypatch.setenv(config.KEY_ENV, "k" * config.MIN_KEY_LENGTH)

    result = runner.invoke(app, ["setup", "fake", "--token", "tok"])

    assert result.exit_code == 0, result.output


def test_accounts_table_has_its_column_headings_and_prints_warnings(runner, configured):
    result = runner.invoke(app, ["accounts"])

    assert result.exit_code == 0, result.output
    (header,) = [line for line in result.stdout.splitlines() if "Institution" in line]
    assert all(heading in header for heading in ("Account", "Balance", "Available"))
    assert "Reauthenticate with Big Bank" in result.stderr


def test_view_table_has_its_column_headings(runner, configured):
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 0, result.output
    assert all(heading in result.stdout for heading in ("Date", "Description", "Account", "Amount"))


def test_view_marks_only_pending_transactions_as_pending(runner, configured):
    result = runner.invoke(app, ["view"])

    lines = result.stdout.splitlines()
    (posted,) = [line for line in lines if "Coffee [Shop]" in line]
    (pending,) = [line for line in lines if "PENDING PURCHASE" in line]
    assert "(pending)" not in posted
    assert "(pending)" in pending


def test_view_lists_undated_first_then_newest_first(runner, configured, fake_provider, monkeypatch):
    _recording_fetch(
        fake_provider,
        monkeypatch,
        [
            _transaction("OLD", datetime(2026, 10, 1, tzinfo=UTC)),
            _transaction("UNDATED", None),
            _transaction("NEW", datetime(2026, 10, 20, tzinfo=UTC)),
            _transaction("MID", datetime(2026, 10, 10, tzinfo=UTC)),
        ],
    )

    result = runner.invoke(app, ["view"])

    assert result.exit_code == 0, result.output
    order = [name for line in result.stdout.splitlines() for name in ("UNDATED", "NEW", "MID", "OLD") if name in line]
    assert order == ["UNDATED", "NEW", "MID", "OLD"]


@pytest.mark.parametrize(
    ("command", "days"), [(["accounts"], 0), (["view"], 30), (["view", "--days", "7"], 7), (["view", "-d", "0"], 0)]
)
def test_history_requested_from_the_provider(runner, configured, fake_provider, monkeypatch, command, days):
    starts = _recording_fetch(fake_provider, monkeypatch)

    before = datetime.now(UTC)
    result = runner.invoke(app, command)
    after = datetime.now(UTC)

    assert result.exit_code == 0, result.output
    (start,) = starts
    assert before - timedelta(days=days) <= start <= after - timedelta(days=days)


def test_view_title_names_the_default_history(runner, configured):
    assert "last 30 days" in runner.invoke(app, ["view"]).stdout


def test_long_error_messages_are_not_wrapped(runner, configured, fake_provider, monkeypatch):
    """Errors keep long paths and commands on one line, so they can be copied."""
    message = "Could not reach https://bridge.example/" + "x" * 150 + "/accounts."

    async def fail(self, start, end=None):
        raise ProviderUnavailableError(message)

    monkeypatch.setattr(fake_provider, "fetch", fail)
    result = runner.invoke(app, ["view"])

    assert result.exit_code == 1
    assert message in result.output


def test_json_output_keeps_decimals_exact_and_refuses_types_json_lacks(capsys):
    _print_json({"amount": Decimal("1.10")})
    assert capsys.readouterr().out == '{"amount":"1.10"}\n'
    with pytest.raises(TypeError, match="set is not JSON serializable"):
        _print_json({"tags": {"a"}})
