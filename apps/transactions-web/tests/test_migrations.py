from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.orm import Session

from transactions_web import models
from transactions_web.db import create_db_engine, run_migrations


def test_upgrading_keeps_existing_rows_and_applies_defaults(tmp_path):
    """Upgrading recreates tables on SQLite; child rows must survive (no cascading deletes)."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'upgrade.db'}")
    run_migrations(engine, "0001")
    with engine.begin() as connection:
        for statement in (
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'a', 'x', '2026-01-01')",
            "INSERT INTO links (id, user_id, provider, encrypted_credentials, created_at, sync_issues) "
            "VALUES (1, 1, 'simplefin', 'x', '2026-01-01', '[]')",
            "INSERT INTO connections (id, link_id, external_id, name) VALUES (1, 1, 'C', 'Bank')",
            "INSERT INTO accounts (id, connection_id, external_id, name, currency, balance, balance_date, extra) "
            "VALUES (1, 1, 'A', 'Chequing', 'CAD', '1', '2026-01-01', '{}')",
            "INSERT INTO transactions (id, account_id, external_id, amount, description, pending, occurred_at, "
            "first_seen_at, extra) VALUES (1, 1, 'T', '-1', 'Coffee', 0, '2026-01-01', '2026-01-01', '{}')",
        ):
            connection.execute(text(statement))

    run_migrations(engine)

    with Session(engine) as session:
        assert session.get_one(models.Link, 1).hidden is False
        assert session.get_one(models.Connection, 1).hidden is False
        assert session.get_one(models.Account, 1).hidden is False
        assert session.get_one(models.Transaction, 1).description == "Coffee"
        user = session.get_one(models.User, 1)
        assert (user.show_money_in, user.show_pending) == (True, True)
        assert user.session_version == 0
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    engine.dispose()


def test_upgrading_adds_session_version_to_existing_users(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'upgrade.db'}")
    run_migrations(engine, "0003")
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'a', 'x', '2026-01-01')")
        )

    run_migrations(engine)

    with Session(engine) as session:
        user = session.get_one(models.User, 1)
        assert (user.username, user.session_version) == ("a", 0)
    engine.dispose()


def test_migrations_produce_the_schema_the_models_declare(tmp_path):
    """Fails when a model change (e.g. a new index) has no migration."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'schema.db'}")
    run_migrations(engine)
    with engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), models.Base.metadata)
    assert diff == []
    engine.dispose()
