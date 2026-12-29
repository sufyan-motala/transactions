"""The restore command in README.md really restores a backup.

It is taken from the README and run with a stand-in for ``docker`` that runs the container's
script here, on a temporary directory in place of the ``/data`` volume. Nothing else of the host is
passed on: the container's user usually can't read the backup, which only its owner may.
"""

import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text

from transactions_web.backup import backup
from transactions_web.db import create_db_engine, run_migrations

README = Path(__file__).resolve().parents[3] / "README.md"
DOCKER = """#!/bin/sh
for script do :; done  # The last argument.
exec sh -c "$(printf '%s' "$script" | sed "s#/data#$VOLUME#g")"
"""


def _restore_command() -> str:
    section = README.read_text().split("\nTo restore:\n")[1].split("\n### ")[0]
    commands = re.findall(r"docker compose run [^`]*", section)
    assert len(commands) == 1
    return commands[0]  # With the list item's indentation, as when copied from the file itself.


def _database(path: Path, value: str, revision: str = "head") -> None:
    """The app's database at ``revision``, with one user named ``value``."""
    engine = create_db_engine(f"sqlite:///{path}")
    run_migrations(engine, revision)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES (:name, 'x', '2026-01-01')"),
            {"name": value},
        )
    engine.dispose()


def _value(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT username FROM users").fetchone()[0]
    finally:
        connection.close()


@pytest.fixture
def volume(tmp_path: Path) -> Path:
    """A new, empty ``/data`` volume."""
    path = tmp_path / "volume"
    path.mkdir()
    return path


@pytest.fixture
def host(tmp_path: Path) -> Path:
    """The directory the command is run in, holding a backup."""
    path = tmp_path / "host"
    path.mkdir()
    _database(tmp_path / "source.db", "from the backup")
    backup(tmp_path / "source.db", path / "transactions-backup.db")
    return path


def _restore(host: Path, volume: Path) -> subprocess.CompletedProcess[str]:
    bin_dir = host.parent / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(DOCKER)
    (bin_dir / "docker").chmod(0o755)
    environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "VOLUME": str(volume)}
    return subprocess.run(
        ["sh", "-c", _restore_command()], cwd=host, env=environment, capture_output=True, text=True, timeout=30
    )


def test_restores_into_a_new_volume(host, volume):
    result = _restore(host, volume)

    assert result.returncode == 0, result.stderr
    assert _value(volume / "transactions-web" / "transactions.db") == "from the backup"


def test_replaces_the_database_and_its_side_files(host, volume):
    directory = volume / "transactions-web"
    directory.mkdir()
    _database(directory / "transactions.db", "old")
    for suffix in ("-wal", "-shm"):
        (directory / f"transactions.db{suffix}").write_bytes(b"stale")

    result = _restore(host, volume)

    assert result.returncode == 0, result.stderr
    assert [path.name for path in directory.iterdir()] == ["transactions.db"]
    assert _value(directory / "transactions.db") == "from the backup"


def test_restores_a_backup_from_the_first_version(host, volume):
    copy = host / "transactions-backup.db"
    copy.unlink()
    _database(copy, "from an old version", revision="0001")

    result = _restore(host, volume)

    assert result.returncode == 0, result.stderr
    directory = volume / "transactions-web"
    # A plain copy of a stopped app's file is in WAL mode; checking it leaves no side files behind.
    assert [path.name for path in directory.iterdir()] == ["transactions.db"]
    assert _value(directory / "transactions.db") == "from an old version"


def _sqlite_file(path: Path, *statements: str) -> None:
    connection = sqlite3.connect(path)
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()


def _unusable(kind: str, copy: Path) -> None:
    """Replace the backup ``copy`` with a file that must not be restored."""
    if kind == "truncated":
        os.truncate(copy, copy.stat().st_size // 2)
        return
    copy.unlink()
    if kind == "empty file":
        copy.touch()
    elif kind == "one byte":
        copy.write_bytes(b"x")  # SQLite opens it as an empty database.
    elif kind == "not a database":
        copy.write_bytes(b"not a database\n" * 1000)
    elif kind == "empty database":
        _sqlite_file(copy, "VACUUM")
        assert copy.stat().st_size > 0
    elif kind == "another app's database":
        _sqlite_file(copy, "CREATE TABLE data (value TEXT)")
    elif kind == "another Alembic app's database":
        _sqlite_file(copy, "CREATE TABLE alembic_version (version_num TEXT)", "CREATE TABLE users (id INTEGER)")
    else:
        assert kind == "missing"


@pytest.mark.parametrize("python_optimize", ["", "1"])
@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "empty file",
        "one byte",
        "not a database",
        "truncated",
        "empty database",
        "another app's database",
        "another Alembic app's database",
    ],
)
def test_without_a_usable_backup_the_database_is_left_alone(host, volume, monkeypatch, kind, python_optimize):
    monkeypatch.setenv("PYTHONOPTIMIZE", python_optimize)  # Skips assert statements.
    directory = volume / "transactions-web"
    directory.mkdir()
    _database(directory / "transactions.db", "old")
    (directory / "transactions.db-wal").write_bytes(b"recent commits")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    _unusable(kind, host / "transactions-backup.db")

    result = _restore(host, volume)

    assert result.returncode != 0
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_copied_files_restore_with_their_wal_once_made_into_one_file(host, volume, tmp_path):
    """The README's way to restore a copy of ``transactions.db`` with its ``-wal`` file."""
    engine = create_db_engine(f"sqlite:///{tmp_path / 'transactions.db'}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO users (username, password_hash, created_at) VALUES ('in the wal', 'x', '2026-01-01')")
        )
    copies = tmp_path / "copies"
    copies.mkdir()
    for suffix in ("", "-wal"):  # As a killed app leaves them: a clean stop would empty the WAL.
        shutil.copy(tmp_path / f"transactions.db{suffix}", copies)
    engine.dispose()

    backup(copies / "transactions.db", host / "transactions-backup.db", force=True)
    result = _restore(host, volume)

    assert result.returncode == 0, result.stderr
    assert _value(volume / "transactions-web" / "transactions.db") == "in the wal"
