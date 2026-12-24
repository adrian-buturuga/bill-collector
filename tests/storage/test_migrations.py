"""Later revisions must be able to rebuild tables without losing or orphaning rows."""

import os
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.storage import repo as storage
from bill_collector.storage.engine import ForeignKeyViolationError

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
ROOT = Path(__file__).parents[2]
PACKAGED = Path(storage.__file__).parent / "migrations" / "versions"
DEPENDENTS = ("secret", "location", "bill", "check_run")

HEAD = "0003"
REVISION = f"""
import sqlalchemy as sa
from alembic import op

revision = "test_next"
down_revision = "{HEAD}"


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
    (folder / "test_next.py").write_text(REVISION + body, encoding="utf-8")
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
    assert query(data_dir, "SELECT version_num FROM alembic_version") == [(HEAD,)]
    assert query(data_dir, "SELECT name FROM sqlite_master WHERE name = 'probe'") == []


def database_at(data_dir: Path, revision: str, *statements: str) -> None:
    """A database as an earlier version left it, with rows in it."""
    data_dir.mkdir()
    config = Config(ROOT / "alembic.ini")
    path = data_dir / "bill-collector.db"
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path.as_posix()}")
    command.upgrade(config, revision)
    with closing(sqlite3.connect(path)) as raw:
        for statement in statements:
            raw.execute(statement.replace("$then", f"'{THEN}'"))
        raw.commit()


THEN = "2026-12-20 08:00:00.000000"
FIRST_VERSION = (
    "INSERT INTO household VALUES ('h', 'Home', 'home')",
    "INSERT INTO account VALUES ('a', 'short', 'h', 'simulated', 'Main', '{}', 'ok')",
    "INSERT INTO location VALUES ('l1', 'a', 'one', NULL, 'One', 25000, 'RON', $then)",
    "INSERT INTO location VALUES ('l2', 'a', 'two', NULL, 'Two', NULL, NULL, $then)",
    "INSERT INTO bill VALUES ('b1', 'l1', '1', 'N1', NULL, '2026-12-28', 500, 'RON', 400, 'RON',"
    " 0, 'open', $then, $then, $then)",
    "INSERT INTO bill VALUES ('b2', 'l1', '2', NULL, NULL, NULL, NULL, NULL, NULL, NULL,"
    " 1, NULL, $then, $then, NULL)",
)


def test_amounts_of_the_first_version_are_as_old_as_their_report(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database_at(data_dir, "0001", *FIRST_VERSION)

    engine = storage.open_database(data_dir)
    repo = storage.Repo(engine)
    one, two = repo.list_locations()
    second, first = repo.list_bills()
    engine.dispose()

    then = datetime(2026, 12, 20, 8, tzinfo=UTC)
    assert (one.balance, one.balance_at, one.balance_given_at) == (Money(25000, "RON"), then, then)
    assert (two.balance, two.balance_at, two.balance_given_at) == (None, then, None)
    assert one.balance_from is two.balance_from is None
    assert first.facts == BillFacts(
        "1",
        "N1",
        None,
        date(2026, 12, 28),
        Money(500, "RON"),
        Money(400, "RON"),
        provider_status="open",
    )
    assert (first.remaining_given_at, first.manual_paid_at, first.last_seen) == (then, then, then)
    assert (second.remaining_given_at, second.explicitly_paid) == (None, True)
    assert query(data_dir, "SELECT version_num FROM alembic_version") == [(HEAD,)]


def test_accounts_of_the_second_version_have_no_known_sign_in(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database_at(data_dir, "0002", *FIRST_VERSION[:2])

    engine = storage.open_database(data_dir)
    [account] = storage.Repo(engine).list_accounts()
    engine.dispose()

    assert (account.id, account.state, account.last_sign_in_at) == ("a", "ok", None)


def test_an_upgrade_that_fails_halfway_changes_nothing(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    # The second table of the upgrade cannot be changed, after the first one was.
    in_the_way = "ALTER TABLE bill ADD COLUMN remaining_given_at DATETIME"
    database_at(data_dir, "0001", *FIRST_VERSION, in_the_way)

    def content() -> list[tuple[object, ...]]:
        return query(data_dir, "SELECT * FROM location") + query(data_dir, "SELECT * FROM bill")

    before = content()

    with pytest.raises(OperationalError):
        storage.open_database(data_dir)

    assert content() == before
    assert query(data_dir, "SELECT version_num FROM alembic_version") == [("0001",)]
    # The next start works once the obstacle is gone.
    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw:
        raw.execute("ALTER TABLE bill DROP COLUMN remaining_given_at")
    engine = storage.open_database(data_dir)
    assert len(storage.Repo(engine).list_bills()) == 2
    engine.dispose()
