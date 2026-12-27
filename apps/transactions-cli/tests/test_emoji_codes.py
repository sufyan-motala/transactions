"""Provider text is shown as sent: Rich would turn `:ATM:` into an emoji by default."""

from dataclasses import replace

from transactions_cli.main import app
from transactions_core import FetchIssue


def test_text_between_colons_is_not_turned_into_emoji(runner, fake_provider, monkeypatch):
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch

    async def fetch_with_colons(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(
            result,
            accounts=[replace(account, name="MY:ID:7") for account in result.accounts],
            transactions=[replace(result.transactions[0], payee=None, description="WD:ATM:1234")],
            issues=[FetchIssue(code="gen.", message="Error:ID:42")],
        )

    monkeypatch.setattr(fake_provider, "fetch", fetch_with_colons)

    view = runner.invoke(app, ["view"])
    accounts = runner.invoke(app, ["accounts"])

    assert view.exit_code == accounts.exit_code == 0
    assert "WD:ATM:1234" in view.stdout
    assert "MY:ID:7" in view.stdout
    assert "MY:ID:7" in accounts.stdout
    assert "Error:ID:42" in view.stderr
