"""SQLite settings and online backups, as described in the README's backup section."""

import sqlite3

from sqlalchemy import text

from transactions_web.db import create_db_engine, run_migrations


def test_sqlite_connections_use_wal_and_enforce_foreign_keys(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'sub' / 'app.db'}")  # creates the directory
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        # Writers wait for locks rather than failing at once (Python's sqlite3 default of 5 seconds).
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000
        # In WAL mode SQLite's default of FULL is kept, so commits are durable.
        assert connection.exec_driver_sql("PRAGMA synchronous").scalar() == 2
    engine.dispose()


def _rows(path) -> list[tuple[str]]:
    with sqlite3.connect(path) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return copy.execute("SELECT username FROM users ORDER BY id").fetchall()


def test_online_backup_of_a_live_wal_database_includes_uncheckpointed_writes(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'live.db'}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES ('a', 'x', '2026-01-01')")
        )
    # The write sits in the -wal file and the engine is still open, as when the app is running.
    assert (tmp_path / "live.db-wal").stat().st_size > 0

    backup_api, vacuum_into = tmp_path / "api.db", tmp_path / "vacuum.db"
    with engine.connect() as connection:
        raw = connection.connection.driver_connection
        assert isinstance(raw, sqlite3.Connection)
        with sqlite3.connect(backup_api) as destination:
            raw.backup(destination)
        destination.close()
        connection.exec_driver_sql(f"VACUUM INTO '{vacuum_into}'")

    assert _rows(backup_api) == [("a",)]
    assert _rows(vacuum_into) == [("a",)]
    engine.dispose()


def test_copying_only_the_main_file_of_a_live_wal_database_loses_recent_writes(tmp_path):
    """Why the README forbids a plain cp: the newest commits live in the -wal file."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'live.db'}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES ('a', 'x', '2026-01-01')")
        )

    (tmp_path / "naive.db").write_bytes((tmp_path / "live.db").read_bytes())

    with sqlite3.connect(tmp_path / "naive.db") as naive:
        tables = {row[0] for row in naive.execute("SELECT name FROM sqlite_master")}
        assert "users" not in tables or naive.execute("SELECT count(*) FROM users").fetchone() == (0,)
    engine.dispose()
