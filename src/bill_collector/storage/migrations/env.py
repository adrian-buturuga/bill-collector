"""Alembic environment, used both by ``open_database`` and the ``alembic`` command."""

from alembic import context
from sqlalchemy import Connection

from bill_collector.storage.engine import IMMEDIATE, migration_transaction, sqlite_engine
from bill_collector.storage.tables import metadata


def _run(connection: Connection) -> None:
    with migration_transaction(connection):
        # The application's chance to act while the write lock is held and nothing has changed.
        before = context.config.attributes.get("before_upgrade")
        if before is not None:
            before(connection)
        # SQLite cannot alter most things in place, hence batch mode for later revisions.
        context.configure(connection=connection, target_metadata=metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()


shared = context.config.attributes.get("connection")
if shared is not None:
    _run(shared)
else:
    engine = sqlite_engine(str(context.config.get_main_option("sqlalchemy.url")))
    try:
        with engine.execution_options(**{IMMEDIATE: True}).connect() as connection:
            _run(connection)
    finally:
        engine.dispose()
