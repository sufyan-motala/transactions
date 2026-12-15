from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection

from transactions_web import models  # noqa: F401  (registers tables on Base.metadata)
from transactions_web.config import database_url_from_env
from transactions_web.db import Base, create_db_engine

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def run_migrations(connection: Connection) -> None:
    """Run migrations on a connection that is not in a transaction."""
    # Batch mode recreates tables to apply changes SQLite cannot ALTER in place: it
    # copies a table, drops the original and renames the copy. Dropping a table with
    # foreign keys enforced would cascade-delete every row referencing it, so
    # enforcement is off while migrating. The pragma has no effect inside a
    # transaction, hence the commits around it.
    is_sqlite = connection.dialect.name == "sqlite"
    if is_sqlite:
        connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
        connection.commit()
    try:
        # SQLite does have transactional DDL, but Alembic assumes it doesn't and would otherwise
        # commit as it goes, leaving the database half-migrated when a migration fails.
        context.configure(
            connection=connection,
            target_metadata=Base.metadata,
            render_as_batch=True,
            transactional_ddl=True,
        )
        with context.begin_transaction():
            if is_sqlite:
                # pysqlite only opens a transaction before INSERT/UPDATE/DELETE, so without this the
                # schema changes would be committed one by one and a failure could not undo them.
                connection.exec_driver_sql("BEGIN")
            context.run_migrations()
            if is_sqlite and connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise RuntimeError("Migration left rows referencing missing parents; rolled back")
    finally:
        if is_sqlite:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            connection.commit()


if context.is_offline_mode():
    context.configure(url=database_url_from_env(), target_metadata=Base.metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()
elif (connection := config.attributes.get("connection")) is not None:
    # Passed in by transactions_web.db.run_migrations at app startup.
    run_migrations(connection)
else:
    with create_db_engine(database_url_from_env()).connect() as connection:
        run_migrations(connection)
