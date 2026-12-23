"""Alembic environment, used both by ``open_database`` and the ``alembic`` command."""

from alembic import context
from sqlalchemy import Connection, create_engine

from bill_collector.storage.tables import metadata


def _run(connection: Connection) -> None:
    # SQLite cannot alter most things in place, hence batch mode for later revisions.
    # Careful: rebuilding a parent table with foreign keys on deletes its children.
    context.configure(connection=connection, target_metadata=metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


shared = context.config.attributes.get("connection")
if shared is not None:
    _run(shared)
else:
    url = str(context.config.get_main_option("sqlalchemy.url"))
    engine = create_engine(url, hide_parameters=True)
    with engine.begin() as connection:
        _run(connection)
    engine.dispose()
