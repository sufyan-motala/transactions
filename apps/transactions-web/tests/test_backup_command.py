"""The ``transactions-web-backup`` command (``transactions_web.backup``)."""

import sqlite3
import subprocess
import sys

import pytest
from sqlalchemy import text

from transactions_web import backup
from transactions_web.db import create_db_engine, run_migrations

SECRET = "backup-test-secret-key-that-must-never-be-printed"
DB_PASSWORD = "db-password-that-must-never-be-printed"


@pytest.fixture
def live_db(tmp_path, monkeypatch):
    """A migrated WAL database with an open engine and a committed, uncheckpointed row."""
    path = tmp_path / "live.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("SECRET_KEY", SECRET)
    engine = create_db_engine(f"sqlite:///{path}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES ('alice', 'x', '2026-01-01')")
        )
    assert (tmp_path / "live.db-wal").stat().st_size > 0
    yield path, engine
    engine.dispose()


def _usernames(path) -> list[str]:
    with sqlite3.connect(path) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        rows = copy.execute("SELECT username FROM users ORDER BY id").fetchall()
    copy.close()
    return [row[0] for row in rows]


def _run(capsys, *argv: str) -> tuple[int, str]:
    code = backup.main(list(argv))
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert SECRET not in output
    assert DB_PASSWORD not in output
    assert "Traceback" not in output
    return code, output


def test_backs_up_a_live_wal_database_while_a_writer_holds_it_open(live_db, tmp_path, capsys):
    path, engine = live_db
    destination = tmp_path / "out" / "backup.db"
    destination.parent.mkdir()
    with engine.connect() as writer:
        # An open writer transaction: its uncommitted row must not appear, the committed one must.
        writer.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES ('pending', 'x', '2026-01-02')")
        )
        code, output = _run(capsys, str(destination))
        writer.rollback()

    assert code == 0, output
    assert "integrity check ok" in output
    assert _usernames(destination) == ["alice"]
    # A self-contained file, not in WAL mode, with no temporary files left behind.
    with sqlite3.connect(destination) as copy:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    copy.close()
    assert sorted(p.name for p in destination.parent.iterdir()) == ["backup.db"]


def test_does_not_need_a_secret_key(live_db, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    code, output = _run(capsys, str(tmp_path / "backup.db"))
    assert code == 0, output


def test_refuses_to_overwrite_an_existing_file(live_db, tmp_path, capsys):
    destination = tmp_path / "backup.db"
    destination.write_bytes(b"keep me")
    code, output = _run(capsys, str(destination))
    assert code == 2
    assert "already exists" in output and "--force" in output
    assert destination.read_bytes() == b"keep me"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []


def test_force_replaces_an_existing_file(live_db, tmp_path, capsys):
    destination = tmp_path / "backup.db"
    destination.write_bytes(b"old")
    code, output = _run(capsys, "--force", str(destination))
    assert code == 0, output
    assert _usernames(destination) == ["alice"]


def test_refuses_a_non_sqlite_database_without_showing_the_url(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://user:{DB_PASSWORD}@db.invalid/transactions")
    code, output = _run(capsys, str(tmp_path / "backup.db"))
    assert code == 2
    assert "Only SQLite" in output and "postgresql" in output
    assert not (tmp_path / "backup.db").exists()


def test_refuses_an_in_memory_database(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    code, output = _run(capsys, str(tmp_path / "backup.db"))
    assert code == 2
    assert "in-memory" in output


def test_refuses_the_database_itself_as_destination(live_db, capsys):
    path, _ = live_db
    before = _usernames(path)
    code, output = _run(capsys, "--force", str(path))
    assert code == 2
    assert "database or one of its files" in output
    code, output = _run(capsys, "--force", f"{path}-wal")
    assert code == 2
    assert _usernames(path) == before


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_refuses_the_files_of_a_symlinked_database(live_db, tmp_path, capsys, monkeypatch, suffix):
    path, _ = live_db
    link = tmp_path / "link.db"
    link.symlink_to(path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{link}")
    # SQLite keeps the side files beside the real database, under its name.
    code, output = _run(capsys, "--force", f"{path}{suffix}")
    assert code == 2
    assert "is the database or one of its files" in output
    assert _usernames(path) == ["alice"]


def test_missing_database_fails_without_creating_one(tmp_path, capsys, monkeypatch):
    missing = tmp_path / "missing.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{missing}")
    code, output = _run(capsys, str(tmp_path / "backup.db"))
    assert code == 1
    assert "Database not found" in output
    assert not missing.exists()
    assert not (tmp_path / "backup.db").exists()


def test_missing_destination_directory_is_a_usage_error(live_db, tmp_path, capsys):
    code, output = _run(capsys, str(tmp_path / "nope" / "backup.db"))
    assert code == 2
    assert "does not exist" in output


def test_a_copy_that_fails_the_integrity_check_is_not_saved(live_db, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(backup, "integrity_problems", lambda connection: ["*** in database main ***"])
    destination = tmp_path / "out"
    destination.mkdir()
    code, output = _run(capsys, str(destination / "backup.db"))
    assert code == 1
    assert "integrity check" in output
    assert list(destination.iterdir()) == []


def test_runs_as_a_module(live_db, tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "transactions_web.backup", str(tmp_path / "backup.db")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert _usernames(tmp_path / "backup.db") == ["alice"]
