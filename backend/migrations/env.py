"""Alembic environment.

Normally driven by `migrate.upgrade()`, which passes in a connection that already holds the migration lock and
an open transaction. The alembic CLI works too (from backend/: `alembic upgrade head`, `alembic revision -m ...`);
it opens its own connection through the same safe engine settings.
"""
import logging.config

from alembic import context

import db
import migrate

if context.config.config_file_name:  # the CLI, reading alembic.ini
    logging.config.fileConfig(context.config.config_file_name, disable_existing_loggers=False)

target_metadata = db.Base.metadata


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",  # SQLite can't ALTER most things in place
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = migrate.migration_engine(db.DATABASE_URL)
    try:
        with engine.begin() as connection:
            _run(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline (--sql) migrations aren't supported; run them against a database.")
run_migrations_online()
