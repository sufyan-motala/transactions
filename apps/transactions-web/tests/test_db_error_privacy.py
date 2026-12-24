"""Database errors are logged, so they must not carry the values being written: bank data and credentials."""

import logging
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from transactions_web import db
from transactions_web.models import Link


def _refuse_inserts(engine, table: str) -> None:
    """Makes every insert into ``table`` fail inside SQLite."""
    with engine.begin() as connection:
        connection.execute(
            text(f"CREATE TRIGGER refuse BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'disk is full'); END")
        )


@pytest.mark.anyio
async def test_a_failed_sync_write_logs_no_transaction_data(
    engine, sync_service, user_id, fake_provider, make_transaction, make_result, caplog
):
    fake_provider.result = make_result(
        [make_transaction("TX-SECRET", datetime(2026, 10, 1, tzinfo=UTC), amount="-4321.09")]
    )
    _refuse_inserts(engine, "transactions")

    with caplog.at_level(logging.ERROR):
        await sync_service.connect(user_id, "fake", "token")

    # The error and the statement are still there to debug with.
    assert "Could not store sync of link" in caplog.text
    assert "disk is full" in caplog.text
    assert "INSERT INTO transactions" in caplog.text
    for value in ("TX-SECRET", "4321.09"):
        assert value not in caplog.text


def test_a_failed_link_write_does_not_show_its_credentials(engine, user_id):
    _refuse_inserts(engine, "links")

    with Session(engine) as session:
        session.add(Link(user_id=user_id, provider="fake", encrypted_credentials="ENCRYPTED-CREDENTIALS"))
        with pytest.raises(DBAPIError, match="disk is full") as error:
            session.commit()

    assert "INSERT INTO links" in str(error.value)
    assert "ENCRYPTED-CREDENTIALS" not in str(error.value)


def test_other_databases_hide_parameters_too(monkeypatch):
    # Their drivers aren't installed here, so check what the engine is created with.
    create_engine = Mock()
    monkeypatch.setattr(db, "create_engine", create_engine)

    db.create_db_engine("postgresql://db.example/transactions")

    create_engine.assert_called_once_with("postgresql://db.example/transactions", hide_parameters=True)
