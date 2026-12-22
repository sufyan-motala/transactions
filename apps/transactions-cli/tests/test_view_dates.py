"""`finance view` shows each transaction on the day it happened where the user is."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from transactions_cli.main import app


@pytest.fixture
def local_timezone(monkeypatch):
    """Sets the system time zone for this test."""

    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("zone", "moment", "shown"),
    [
        # 21:30 on 31 October in Toronto, already November in UTC.
        ("America/Toronto", datetime(2026, 11, 1, 1, 30, tzinfo=UTC), "2026-10-31"),
        # 08:30 on 1 January in Tokyo, still December in UTC.
        ("Asia/Tokyo", datetime(2026, 12, 31, 23, 30, tzinfo=UTC), "2027-01-01"),
        ("UTC", datetime(2026, 11, 1, 1, 30, tzinfo=UTC), "2026-11-01"),
    ],
)
def test_view_shows_the_local_date(runner, fake_provider, monkeypatch, local_timezone, zone, moment, shown):
    local_timezone(zone)
    assert runner.invoke(app, ["setup", "fake", "--token", "tok"]).exit_code == 0
    fetch = fake_provider.fetch

    async def fetch_at_moment(self, start, end=None):
        result = await fetch(self, start, end)
        return replace(result, transactions=[replace(result.transactions[0], posted_at=moment)])

    monkeypatch.setattr(fake_provider, "fetch", fetch_at_moment)

    table = runner.invoke(app, ["view"])
    as_json = runner.invoke(app, ["view", "--json"])

    assert table.exit_code == 0, table.output
    assert shown in table.stdout
    # JSON keeps the exact UTC instant.
    assert json.loads(as_json.stdout)["transactions"][0]["posted_at"] == moment.isoformat()
