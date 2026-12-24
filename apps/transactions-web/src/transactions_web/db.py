from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import JSON, DateTime, Engine, MetaData, String, TypeDecorator, create_engine, event, make_url
from sqlalchemy.orm import DeclarativeBase

MIGRATIONS_LOCATION = "transactions_web:migrations"
BUSY_TIMEOUT = timedelta(seconds=30)
"""How long a write waits for SQLite's single write lock, which storing a very large sync can hold for seconds."""


class UTCDateTime(TypeDecorator[datetime]):
    """Stores timezone-aware datetimes as naive UTC, since SQLite has no timezone support."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetimes cannot be stored; use timezone-aware UTC datetimes")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


class DecimalText(TypeDecorator[Decimal]):
    """Stores decimals exactly as text; SQLite would otherwise round-trip them through float."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Any) -> str | None:
        return None if value is None else str(value)

    def process_result_value(self, value: str | None, dialect: Any) -> Decimal | None:
        return None if value is None else Decimal(value)


class Base(DeclarativeBase):
    # Named constraints let Alembic alter them later, which SQLite requires.
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        datetime: UTCDateTime,
        Decimal: DecimalText,
        dict[str, Any]: JSON,
        list[str]: JSON,
    }


def utcnow() -> datetime:
    return datetime.now(UTC)


def create_db_engine(url: str) -> Engine:
    # hide_parameters: errors are logged, and would otherwise quote the values being written, such as transactions.
    database_url = make_url(url)
    if database_url.get_backend_name() != "sqlite":
        return create_engine(url, hide_parameters=True)

    if database_url.database and database_url.database != ":memory:":
        Path(database_url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        url,
        hide_parameters=True,
        connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT.total_seconds()},
    )
    event.listen(engine, "connect", _configure_sqlite)
    return engine


def _configure_sqlite(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    # Foreign keys (and so cascading deletes) are off by default in SQLite.
    cursor.execute("PRAGMA foreign_keys = ON")
    # Lets the background sync write while requests read.
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.close()


def run_migrations(engine: Engine, revision: str = "head") -> None:
    """Upgrade the database schema to ``revision``, by default the latest migration."""
    config = AlembicConfig()
    config.set_main_option("script_location", MIGRATIONS_LOCATION)
    # Not in a transaction: the migration environment manages its own (see migrations/env.py).
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
