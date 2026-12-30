"""Pins the account currency refresh, which mutation testing showed was untested."""

from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.models import Account, Link

pytestmark = pytest.mark.anyio


async def test_a_corrected_account_currency_is_stored(sync_service, engine, user_id, fake_provider, make_result):
    await sync_service.connect(user_id, "fake", "token")
    result = make_result([])
    fake_provider.result = replace(result, accounts=[replace(result.accounts[0], currency="USD")])

    with Session(engine) as session:
        link_id = session.scalars(select(Link.id)).one()
    await sync_service.sync_link(link_id)

    with Session(engine) as session:
        assert session.scalars(select(Account.currency)).all() == ["USD"]
