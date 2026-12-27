"""Text from a provider can't send control codes to the terminal."""

import json
from dataclasses import replace

import pytest

from transactions_cli.main import app

# Clear the screen, set the window title, then an 8-bit control sequence introducer.
HOSTILE = "Shop\x1b[2J\x1b]0;title\x07\x9b31m\x7f"


@pytest.mark.parametrize("command", ["accounts", "view"])
def test_provider_text_is_printed_without_control_codes(runner, fake_provider, monkeypatch, command):
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch

    async def fetch_hostile(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(
            result,
            connections=[replace(result.connections[0], name=HOSTILE)],
            accounts=[replace(result.accounts[0], name=HOSTILE, currency=HOSTILE)],
            transactions=[replace(result.transactions[0], payee=HOSTILE)],
            issues=[replace(result.issues[0], message=HOSTILE)],
        )

    monkeypatch.setattr(fake_provider, "fetch", fetch_hostile)

    # color=True keeps Click from stripping escape codes, as a real terminal receives them.
    result = runner.invoke(app, [command], color=True)

    assert result.exit_code == 0, result.output
    for output in (result.stdout, result.stderr):
        assert "Shop" in output
        # Not every ESC: forced colour adds the CLI's own.
        for code in ("\x1b[2J", "\x1b]", "\x07", "\x9b", "\x7f"):
            assert code not in output


@pytest.mark.parametrize(("command", "records"), [("accounts", "accounts"), ("view", "transactions")])
def test_json_escapes_control_codes_and_keeps_other_text(runner, fake_provider, monkeypatch, command, records):
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch
    codes = "".join(map(chr, (*range(0x20), *range(0x7F, 0xA0))))
    extra = {f"clé{codes}": f"Café 東京 😀\xa0{codes}"}

    async def fetch_hostile(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(result, **{records: [replace(getattr(result, records)[0], extra=extra)]})

    monkeypatch.setattr(fake_provider, "fetch", fetch_hostile)

    result = runner.invoke(app, [command, "--json"], color=True)

    assert result.exit_code == 0, result.output
    assert not set(codes) - {"\n"} & set(result.stdout)
    assert result.stdout.count("\n") == 1  # Only the one print() adds.
    assert "Café 東京 😀\xa0" in result.stdout
    assert json.loads(result.stdout)[records][0]["extra"] == extra
