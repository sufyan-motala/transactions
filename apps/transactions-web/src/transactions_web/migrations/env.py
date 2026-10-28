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
    # Batch mode recreates tables to apply changes SQLite cannot ALTER in place.
    context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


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
