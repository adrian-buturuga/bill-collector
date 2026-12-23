"""Later revisions must be able to rebuild tables without losing or orphaning rows."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.storage import repo as storage
from bill_collector.storage.engine import ForeignKeyViolationError

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
ROOT = Path(__file__).parents[2]
PACKAGED = Path(storage.__file__).parent / "migrations" / "versions"
DEPENDENTS = ("secret", "location", "bill", "check_run")

REVISION = """
import sqlalchemy as sa
from alembic import op

revision = "test_0002"
down_revision = "0001"


def upgrade():
"""
REBUILD_ACCOUNT = """
    with op.batch_alter_table("account", recreate="always") as batch:
        batch.add_column(sa.Column("note", sa.String()))
"""
ORPHAN = """
    op.create_table("probe", sa.Column("id", sa.Integer()))
    op.execute("INSERT INTO secret VALUES ('ghost', 'session', x'00', '2026-01-01')")
"""


def populate(data_dir: Path) -> None:
    engine = storage.open_database(data_dir)
    repo = storage.Repo(engine)
    home = repo.add_household("Home")
    account = repo.add_account(home.id, "simulated", "Main", {})
    bill = BillFacts("b1", None, None, None, None, None)
    repo.save_locations(account.id, [LocationFacts("l1", "label", (bill,))], NOW)
    repo.put_secret(account.id, "session", b"sealed", NOW)
    repo.start_run(account.id, NOW)
    engine.dispose()


def add_revision(config: Config, folder: Path, body: str) -> None:
    folder.mkdir()
    (folder / "test_0002.py").write_text(REVISION + body, encoding="utf-8")
    config.set_main_option("path_separator", "os")
    config.set_main_option("version_locations", f"{PACKAGED}{os.pathsep}{folder}")


def upgrade_with(
    how: str, data_dir: Path, body: str, monkeypatch: pytest.MonkeyPatch
) -> Engine | None:
    """Apply one more revision, through the application or through ``alembic``."""
    folder = data_dir.parent / "revisions"
    if how == "command":
        config = Config(ROOT / "alembic.ini")
        config.set_main_option(
            "sqlalchemy.url", f"sqlite:///{(data_dir / 'bill-collector.db').as_posix()}"
        )
        add_revision(config, folder, body)
        command.upgrade(config, "head")
        return None
    packaged_config = storage.migration_config

    def with_test_revision() -> Config:
        config = packaged_config()
        add_revision(config, folder, body)
        return config

    monkeypatch.setattr(storage, "migration_config", with_test_revision)
    return storage.open_database(data_dir)


def query(data_dir: Path, sql: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw:
        return raw.execute(sql).fetchall()


def rows(data_dir: Path) -> list[int]:
    counts = [query(data_dir, f"SELECT count(*) FROM {table}") for table in DEPENDENTS]  # noqa: S608
    return [int(str(count[0][0])) for count in counts]


@pytest.mark.parametrize("how", ["application", "command"])
def test_rebuilding_a_parent_table_keeps_its_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    data_dir = tmp_path / "data"
    populate(data_dir)

    engine = upgrade_with(how, data_dir, REBUILD_ACCOUNT, monkeypatch)

    assert rows(data_dir) == [1, 1, 1, 1]
    assert query(data_dir, "SELECT note FROM account") == [(None,)]
    if engine is not None:
        with engine.connect() as first, engine.connect() as second:
            for connection in (first, second):
                assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        engine.dispose()


@pytest.mark.parametrize("how", ["application", "command"])
def test_a_revision_that_orphans_rows_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    data_dir = tmp_path / "data"
    populate(data_dir)

    with pytest.raises(ForeignKeyViolationError) as error:
        upgrade_with(how, data_dir, ORPHAN, monkeypatch)

    assert "ghost" not in str(error.value)
    assert rows(data_dir) == [1, 1, 1, 1]
    assert query(data_dir, "SELECT version_num FROM alembic_version") == [("0001",)]
    assert query(data_dir, "SELECT name FROM sqlite_master WHERE name = 'probe'") == []
