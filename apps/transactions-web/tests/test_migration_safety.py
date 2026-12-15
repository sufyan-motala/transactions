"""Migration safety: empty and populated databases, a single head, models in sync, downgrades."""

import sqlite3

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from transactions_web import models
from transactions_web.db import MIGRATIONS_LOCATION, Base, create_db_engine, run_migrations


def _alembic_config(engine: Engine, connection) -> AlembicConfig:
    config = AlembicConfig()
    config.set_main_option("script_location", MIGRATIONS_LOCATION)
    config.attributes["connection"] = connection
    return config


def _script() -> ScriptDirectory:
    config = AlembicConfig()
    config.set_main_option("script_location", MIGRATIONS_LOCATION)
    return ScriptDirectory.from_config(config)


def _revisions_oldest_first() -> list[str]:
    return [revision.revision for revision in reversed(list(_script().walk_revisions()))]


def _engine(tmp_path, name: str = "test.db") -> Engine:
    return create_db_engine(f"sqlite:///{tmp_path / name}")


def _insert_initial_rows(engine: Engine) -> None:
    """Representative rows valid for the initial schema; later columns all have defaults."""
    with engine.begin() as connection:
        for statement in (
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'a', 'hash', '2026-01-01')",
            "INSERT INTO links (id, user_id, provider, encrypted_credentials, created_at, sync_issues) "
            "VALUES (1, 1, 'simplefin', 'ciphertext', '2026-01-01', '[]')",
            "INSERT INTO connections (id, link_id, external_id, name) VALUES (1, 1, 'C', 'Bank')",
            "INSERT INTO accounts (id, connection_id, external_id, name, currency, balance, balance_date, extra) "
            "VALUES (1, 1, 'A', 'Chequing', 'CAD', '1234.56', '2026-01-01', '{}')",
            "INSERT INTO transactions (id, account_id, external_id, amount, description, pending, occurred_at, "
            "first_seen_at, extra) VALUES (1, 1, 'T', '-12.34', 'Coffee', 0, '2026-01-01', '2026-01-01', '{}')",
        ):
            connection.execute(text(statement))


def _assert_initial_rows_intact(engine: Engine) -> None:
    with Session(engine) as session:
        assert session.get_one(models.User, 1).username == "a"
        link = session.get_one(models.Link, 1)
        assert (link.provider, link.encrypted_credentials) == ("simplefin", "ciphertext")
        assert session.get_one(models.Connection, 1).name == "Bank"
        assert str(session.get_one(models.Account, 1).balance) == "1234.56"
        transaction = session.get_one(models.Transaction, 1)
        assert (str(transaction.amount), transaction.description) == ("-12.34", "Coffee")


def test_there_is_a_single_head_and_a_linear_history():
    script = _script()
    assert len(script.get_heads()) == 1
    revisions = list(script.walk_revisions())
    assert all(len(revision.nextrev) <= 1 for revision in revisions)
    assert [r.down_revision for r in revisions].count(None) == 1  # one base


def test_migrations_apply_to_an_empty_database_and_match_the_models(tmp_path):
    engine = _engine(tmp_path)
    run_migrations(engine)

    assert set(inspect(engine).get_table_names()) == {*Base.metadata.tables, "alembic_version"}
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [
            _script().get_current_head()
        ]
        diff = compare_metadata(MigrationContext.configure(connection, opts={"render_as_batch": True}), Base.metadata)
    assert diff == []
    engine.dispose()


def test_running_migrations_twice_changes_nothing(tmp_path):
    engine = _engine(tmp_path)
    run_migrations(engine)
    _insert_initial_rows(engine)
    run_migrations(engine)
    _assert_initial_rows_intact(engine)
    engine.dispose()


def test_upgrading_from_every_revision_keeps_data_and_leaves_no_orphans(tmp_path):
    revisions = _revisions_oldest_first()
    assert len(revisions) >= 2
    for index, start in enumerate(revisions):
        engine = _engine(tmp_path, f"from-{start}.db")
        # Seed the oldest schema, then walk up one revision at a time to the one under test.
        run_migrations(engine, revisions[0])
        _insert_initial_rows(engine)
        for revision in revisions[1 : index + 1]:
            run_migrations(engine, revision)

        run_migrations(engine)

        _assert_initial_rows_intact(engine)
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        engine.dispose()


def test_a_failing_migration_rolls_back_and_keeps_the_data(tmp_path):
    """A migration that leaves orphaned rows is refused, and the database stays at the old revision."""
    engine = _engine(tmp_path)
    run_migrations(engine, "0003")
    _insert_initial_rows(engine)
    raw = sqlite3.connect(tmp_path / "test.db")
    raw.execute("PRAGMA foreign_keys = OFF")
    raw.execute(
        "INSERT INTO links (id, user_id, provider, encrypted_credentials, created_at, sync_issues) "
        "VALUES (2, 999, 'simplefin', 'x', '2026-01-01', '[]')"
    )
    raw.commit()
    raw.close()

    with pytest.raises(RuntimeError, match="missing parents"):
        run_migrations(engine)

    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "0003"
        assert "session_version" not in {c["name"] for c in inspect(connection).get_columns("users")}
        assert connection.exec_driver_sql("SELECT count(*) FROM links").scalar() == 2
    engine.dispose()


def test_downgrading_to_the_base_and_back_works_and_keeps_data_where_tables_remain(tmp_path):
    engine = _engine(tmp_path)
    run_migrations(engine)
    _insert_initial_rows(engine)

    with engine.connect() as connection:
        config = _alembic_config(engine, connection)
        command.downgrade(config, "0003")
        assert "session_version" not in {c["name"] for c in inspect(connection).get_columns("users")}
        assert connection.exec_driver_sql("SELECT username FROM users").scalar() == "a"
        command.upgrade(config, "head")
        assert connection.exec_driver_sql("SELECT username FROM users").scalar() == "a"
        assert connection.exec_driver_sql("SELECT count(*) FROM transactions").scalar() == 1
