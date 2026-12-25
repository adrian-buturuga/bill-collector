"""What the revisions of the application create, to tell its own databases from changed ones."""

import sqlite3
from functools import cache

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from bill_collector.storage.engine import sqlite_engine

# Made by SQLite itself: by ANALYZE, and once a table has numbered its rows.
_STATISTICS = frozenset({"sqlite_sequence", *(f"sqlite_stat{number}" for number in range(1, 5))})
# How SQLite itself starts the stored text of each kind; a virtual table starts differently.
_STARTS = {"table": ("CREATE TABLE ",), "index": ("CREATE INDEX ", "CREATE UNIQUE INDEX ")}


def migration_config() -> Config:
    """Where the revisions are, wherever the package is installed."""
    config = Config()
    config.set_main_option("script_location", "bill_collector.storage:migrations")
    return config


def known_revisions() -> frozenset[str]:
    """Every revision that this version can open."""
    scripts = ScriptDirectory.from_config(migration_config())
    return frozenset(script.revision for script in scripts.walk_revisions())


@cache
def _created_at(revision: str) -> frozenset[tuple[str, str, str]]:
    """The type, name and table of everything in a new database of this revision."""
    config = migration_config()
    engine = sqlite_engine("sqlite://")
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
            found = connection.exec_driver_sql("SELECT type, name, tbl_name FROM sqlite_master")
            return frozenset((kind, name, table) for kind, name, table in found)
    finally:
        engine.dispose()


def _is_own(
    ours: frozenset[tuple[str, str, str]],
    kind: str,
    name: str,
    table: str,
    page: int,
    text: str | None,
) -> bool:
    # A virtual table has no pages of its own, and only an index can be without a text.
    if kind not in _STARTS or not page:
        return False
    if text is None:
        return (
            kind == "index"
            and name.startswith("sqlite_autoindex_")
            and ("table", table, table) in ours
        )
    if not text.startswith(_STARTS[kind]):
        return False
    return (kind, name, table) in ours or (kind == "table" and name in _STATISTICS)


def holds_only_own(database: sqlite3.Connection, revision: str) -> bool:
    """Whether there is no trigger, view, virtual table, or table or index of another's making.

    Only the list of what is in the database is read; nothing of it is run.
    """
    ours = _created_at(revision)
    found = database.execute("SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master")
    return all(_is_own(ours, *row) for row in found.fetchall())
