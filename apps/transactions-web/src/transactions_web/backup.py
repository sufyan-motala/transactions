"""Online backup of the web app's SQLite database: ``transactions-web-backup <destination>``.

The database is found exactly as the app finds it (``DATABASE_URL``, or the default file in
``$XDG_DATA_HOME``). The copy is taken with SQLite's online backup API, so it is consistent
while the app keeps running in WAL mode, and is written to a temporary file beside the
destination, checked with ``PRAGMA integrity_check`` and only then moved into place.

``SECRET_KEY`` is not needed and never read: the backup copies the database as it is, with
provider credentials still encrypted. Keep the key separately (see the README).

Exit codes: 0 on success, 1 if the backup failed (missing database, SQLite error or a copy
that fails the integrity check), 2 for invalid usage (bad arguments, a database that is not
SQLite, a destination that is the database itself or already exists without ``--force``).
"""

import argparse
import os
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import make_url
from sqlalchemy.exc import ArgumentError

from .config import database_url_from_env

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_SIDE_FILES = ("-wal", "-shm", "-journal")


class BackupError(Exception):
    """An expected failure, reported as a one-line message without a traceback."""

    def __init__(self, message: str, exit_code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def sqlite_database_path(url: str) -> Path:
    """The file behind a SQLite ``DATABASE_URL``. The URL itself is never shown, as it may hold credentials."""
    try:
        parsed = make_url(url)
    except ArgumentError:
        raise BackupError("DATABASE_URL is not a valid database URL.", EXIT_USAGE) from None
    if parsed.get_backend_name() != "sqlite":
        raise BackupError(
            f"Only SQLite databases can be backed up with this command; DATABASE_URL uses "
            f"{parsed.get_backend_name()!r}. Use that database's own backup tools.",
            EXIT_USAGE,
        )
    if not parsed.database or parsed.database == ":memory:" or parsed.query.get("mode") == "memory":
        raise BackupError(
            "DATABASE_URL points to an in-memory SQLite database, which has nothing to back up.", EXIT_USAGE
        )
    return Path(parsed.database)


def integrity_problems(connection: sqlite3.Connection) -> list[str]:
    """``PRAGMA integrity_check`` results; empty when the database is sound."""
    rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check").fetchall()]
    return [] if rows == ["ok"] else rows


def backup(source: Path, destination: Path, *, force: bool = False) -> int:
    """Copy ``source`` to ``destination`` atomically and return the copy's size in bytes."""
    if not source.is_file():
        raise BackupError(f"Database not found at {source}. Check DATABASE_URL or XDG_DATA_HOME.")
    if destination.is_dir():
        raise BackupError(f"{destination} is a directory; give a file name for the backup.", EXIT_USAGE)
    # SQLite follows a symlink, and names the side files after the real database.
    database = source.resolve()
    database_files = {database, *(database.with_name(database.name + suffix) for suffix in _SIDE_FILES)}
    if destination.resolve() in database_files:
        raise BackupError("The destination is the database or one of its files; choose another file.", EXIT_USAGE)
    if destination.exists() and not force:
        raise BackupError(f"{destination} already exists; pass --force to replace it.", EXIT_USAGE)
    if not destination.parent.is_dir():
        raise BackupError(f"Directory {destination.parent} does not exist.", EXIT_USAGE)

    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        _copy(source, temporary)
        _move_into_place(temporary, destination, force=force)
    finally:
        temporary.unlink(missing_ok=True)
        for suffix in _SIDE_FILES:
            Path(f"{temporary}{suffix}").unlink(missing_ok=True)
    return destination.stat().st_size


def _copy(source: Path, temporary: Path) -> None:
    # ``mode=rw`` opens the existing file only: a missing database is an error, never created empty.
    source_connection = sqlite3.connect(f"{source.resolve().as_uri()}?mode=rw", uri=True)
    try:
        copy = sqlite3.connect(temporary)
        try:
            source_connection.backup(copy)
            # The copy inherits WAL mode; make it one self-contained file for storing and restoring.
            copy.execute("PRAGMA journal_mode=DELETE")
            problems = integrity_problems(copy)
        finally:
            copy.close()
    except sqlite3.Error as error:
        raise BackupError(f"Backup failed: {error}") from None
    finally:
        source_connection.close()
    if problems:
        shown = "; ".join(problems[:5])
        raise BackupError(f"The backup failed its integrity check, so it was not saved: {shown}")


def _move_into_place(temporary: Path, destination: Path, *, force: bool) -> None:
    if force:
        os.replace(temporary, destination)
        return
    # A hard link never replaces an existing file, even one created since the check above.
    try:
        os.link(temporary, destination)
    except FileExistsError:
        raise BackupError(f"{destination} already exists; pass --force to replace it.", EXIT_USAGE) from None
    except OSError:
        # Filesystems without hard links: fall back to a rename after the existence check.
        if destination.exists():
            raise BackupError(f"{destination} already exists; pass --force to replace it.", EXIT_USAGE) from None
        os.replace(temporary, destination)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="transactions-web-backup",
        description="Back up the web app's SQLite database while it runs. "
        "The database is found from DATABASE_URL, as the app does. SECRET_KEY is not included: keep it separately.",
    )
    parser.add_argument("destination", type=Path, help="file to write the backup to")
    parser.add_argument("--force", action="store_true", help="replace the destination if it exists")
    arguments = parser.parse_args(argv)

    try:
        source = sqlite_database_path(database_url_from_env())
        size = backup(source, arguments.destination, force=arguments.force)
    except BackupError as error:
        print(f"transactions-web-backup: {error}", file=sys.stderr)
        return error.exit_code
    except OSError as error:
        print(f"transactions-web-backup: Backup failed: {error.strerror or error}", file=sys.stderr)
        return EXIT_FAILED
    print(f"Backed up {source} to {arguments.destination} ({size} bytes, integrity check ok).")
    return EXIT_OK


def start() -> None:
    sys.exit(main())


if __name__ == "__main__":
    start()
