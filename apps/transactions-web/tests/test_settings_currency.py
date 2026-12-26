"""An account's balance in Settings names its currency exactly once."""

import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from transactions_web.models import Account, Connection, Link, User


@pytest.mark.parametrize(
    ("currency", "balance"),
    [
        ("CAD", "$12.50 CAD"),
        ("KWD", "12.500 KWD"),
        ("CHF", "12.50 CHF"),
        ("https://www.example.com/points", "12.50 https://www.example.com/points"),
    ],
)
def test_balance_names_its_currency_once(client, register, currency, balance):
    register()
    moment = datetime(2026, 11, 28, tzinfo=UTC)
    with Session(client.app.state.engine) as session:
        user_id = session.scalars(select(User.id)).one()
        link = Link(user_id=user_id, provider="fake", encrypted_credentials="unused")
        link.created_at = moment
        session.add(link)
        session.flush()
        connection = Connection(link_id=link.id, external_id="c1", name="Bank")
        session.add(connection)
        session.flush()
        session.add(
            Account(
                connection_id=connection.id,
                external_id="a1",
                name="Savings",
                currency=currency,
                balance=Decimal("12.5"),
                balance_date=moment,
            )
        )
        session.commit()

    page = client.get("/settings").text

    shown = re.search(r'font-mono text-gray-400[^"]*">(.*?)</div>', page, re.S)
    assert shown
    assert " ".join(re.sub(r"<[^>]+>", " ", shown.group(1)).split()) == balance
