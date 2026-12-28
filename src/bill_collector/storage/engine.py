"""SQLite engines that behave the same for the application and the ``alembic`` command."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, Connection, Engine, create_engine, event
from sqlalchemy.pool import ConnectionPoolEntry

IMMEDIATE = "sqlite_immediate"


class ForeignKeyViolationError(RuntimeError):
    """A migration would leave rows whose parent is missing."""


def _configure_connection(
    dbapi_connection: sqlite3.Connection, record: ConnectionPoolEntry
) -> None:
    # sqlite3 would otherwise start transactions late and on its own; see _begin.
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    # What is deleted or replaced is overwritten, so that no old secret stays in free pages.
    cursor.execute("PRAGMA secure_delete=ON")
    cursor.close()


def _begin(connection: Connection) -> None:
    immediate = connection.get_execution_options().get(IMMEDIATE)
    connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")


def sqlite_engine(url: str | URL) -> Engine:
    """An engine with foreign keys, WAL, overwriting deletes, real transactions and no values
    in errors.
    """
    engine = create_engine(url, hide_parameters=True)
    event.listen(engine, "connect", _configure_connection)
    event.listen(engine, "begin", _begin)
    return engine


def _enforce_foreign_keys(connection: Connection, enforced: bool) -> None:
    # SQLite ignores this inside a transaction, and exec_driver_sql would begin one.
    cursor = connection.connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON" if enforced else "PRAGMA foreign_keys=OFF")
    cursor.close()


@contextmanager
def migration_transaction(connection: Connection) -> Iterator[None]:
    """Run revisions in one transaction in which tables can safely be rebuilt.

    Rebuilding drops the old table, which with foreign keys on would cascade-delete its
    children. So they are off meanwhile, and checked as a whole before committing.
    """
    _enforce_foreign_keys(connection, False)
    try:
        with connection.begin():
            yield
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise ForeignKeyViolationError("migration would leave rows without their parent")
    finally:
        _enforce_foreign_keys(connection, True)
