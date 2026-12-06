"""Alembic environment. The database URL comes from the app settings (DATABASE_URL), never from alembic.ini."""
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from tradeplat.core.config import Settings
from tradeplat.db import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Tests and tools may pass a URL programmatically; otherwise use the app's DATABASE_URL.
url: str = config.attributes.get("database_url") or Settings().database_url


def run_migrations_offline() -> None:
    # render_as_batch: SQLite cannot ALTER columns, so Alembic rebuilds the table instead (no-op on Postgres).
    context.configure(url=url, literal_binds=True, target_metadata=Base.metadata, render_as_batch=True,
                      compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True,
                          compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
