"""The restore command in README.md really restores a backup.

It is taken from the README and run with a stand-in for ``docker`` that runs the container's
script here, on a temporary directory in place of the ``/data`` volume. Nothing else of the host is
passed on: the container's user usually can't read the backup, which only its owner may.
"""

import os
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest

from transactions_web.backup import backup

README = Path(__file__).resolve().parents[3] / "README.md"
DOCKER = """#!/bin/sh
for script do :; done  # The last argument.
exec sh -c "$(printf '%s' "$script" | sed "s#/data#$VOLUME#g")"
"""


def _restore_command() -> str:
    section = README.read_text().split("\nTo restore:\n")[1].split("\n### ")[0]
    commands = re.findall(r"docker compose run [^`]*", section)
    assert len(commands) == 1
    return commands[0]


def _database(path: Path, value: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE data (value TEXT)")
    connection.execute("INSERT INTO data VALUES (?)", (value,))
    connection.execute("INSERT INTO data VALUES (?)", ("x" * 100_000,))  # Many pages, so it can be cut short.
    connection.commit()
    connection.close()


def _value(path: Path) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT value FROM data").fetchone()[0]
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


@pytest.mark.parametrize("backup_file", ["missing", "empty", "truncated"])
def test_without_a_usable_backup_the_database_is_left_alone(host, volume, backup_file):
    directory = volume / "transactions-web"
    directory.mkdir()
    _database(directory / "transactions.db", "old")
    (directory / "transactions.db-wal").write_bytes(b"recent commits")
    copy = host / "transactions-backup.db"
    if backup_file == "missing":
        copy.unlink()
    else:
        os.truncate(copy, 0 if backup_file == "empty" else copy.stat().st_size // 2)

    result = _restore(host, volume)

    assert result.returncode != 0
    assert (directory / "transactions.db-wal").read_bytes() == b"recent commits"
    (directory / "transactions.db-wal").unlink()  # Not a real one, so SQLite couldn't use it.
    assert _value(directory / "transactions.db") == "old"
