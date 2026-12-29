"""Later revisions must be able to rebuild tables without losing or orphaning rows."""

import errno
import os
import sqlite3
import stat
import sys
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from sqlalchemy import CheckConstraint, Engine, text
from sqlalchemy.exc import OperationalError

from bill_collector.connectors.base import ErrorCategory

from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.storage import backup
from bill_collector.storage import repo as storage
from bill_collector.storage.engine import ForeignKeyViolationError
from bill_collector.storage.tables import metadata

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
ROOT = Path(__file__).parents[2]
PACKAGED = Path(storage.__file__).parent / "migrations" / "versions"
DEPENDENTS = ("secret", "location", "bill", "check_run", "login_attempt")

HEAD = "0005"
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
    account = repo.add_account(home.id, "simulated", "Main")
    bill = BillFacts("b1", None, None, None, None, None)
    repo.save_locations(account.id, [LocationFacts("l1", "label", (bill,))], NOW)
    repo.put_secret(account.id, "session", b"sealed", NOW)
    repo.start_run(account.id, NOW)
    repo.add_login_attempt(account.id, NOW, older_than=NOW)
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

    assert rows(data_dir) == [1, 1, 1, 1, 1]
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
    assert rows(data_dir) == [1, 1, 1, 1, 1]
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


COPY = "bill-collector.before-0003.db"
SECOND_HOUSEHOLD = (
    "INSERT INTO household VALUES ('p', 'Parents', 'parents')",
    "INSERT INTO account VALUES ('z', 'other', 'p', 'simulated', 'Theirs', '{}',"
    " 'action_required', $then)",
    "INSERT INTO location VALUES ('l3', 'z', 'three', 'p', 'Three', -100, 'RON', $then, $then)",
    "INSERT INTO secret VALUES ('a', 'credentials', x'0102', $then)",
    "INSERT INTO secret VALUES ('z', 'session', x'0304', $then)",
    "INSERT INTO check_run VALUES ('r1', 'a', $then, $then, 'failed', 'blocked', 0)",
    "INSERT INTO check_run VALUES ('r2', 'z', $then, NULL, 'running', NULL, 0)",
    "INSERT INTO admin VALUES (1, 'hash', $then)",
    "INSERT INTO meta VALUES ('database-id', x'05')",
)


def third_version(data_dir: Path, *more: str) -> None:
    """A database of revision 0003 with two households, bills, a manual mark and secrets."""
    upgraded = (
        "INSERT INTO household VALUES ('h', 'Home', 'home')",
        "INSERT INTO account VALUES ('a', 'short', 'h', 'simulated', 'Main',"
        " '{\"region\": \"north\"}', 'ok', NULL)",
        "INSERT INTO location VALUES ('l1', 'a', 'one', NULL, 'One', 25000, 'RON', $then, $then)",
        "INSERT INTO bill VALUES ('b1', 'l1', '1', 'N1', NULL, '2026-12-28', 500, 'RON', 400,"
        " 'RON', 0, 'open', $then, $then, $then, $then)",
    )
    database_at(data_dir, "0003", *upgraded, *SECOND_HOUSEHOLD, *more)


def content(path: Path) -> dict[str, list[dict[str, object]]]:
    """Every row of every table, by column name."""
    with closing(sqlite3.connect(path)) as raw:
        raw.row_factory = sqlite3.Row
        tables = [
            row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        return {
            table: [dict(row) for row in raw.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608
            for table in tables
        }


def copies(data_dir: Path) -> list[str]:
    return sorted(path.name for path in data_dir.iterdir() if "before" in path.name)


def open_and_close(data_dir: Path) -> None:
    storage.open_database(data_dir).dispose()


def test_upgrading_the_third_version_keeps_every_value(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    before = content(data_dir / "bill-collector.db")

    open_and_close(data_dir)

    for account in before["account"]:
        del account["settings"]
    for location in before["location"]:
        location["dismissed"] = None
    for bill in before["bill"]:
        bill["total_changed_at"] = None
    before["alembic_version"] = [{"version_num": HEAD}]
    before["login_attempt"] = []
    assert content(data_dir / "bill-collector.db") == before


def test_upgrading_the_fourth_version_adds_an_empty_count(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database_at(
        data_dir,
        "0004",
        "INSERT INTO household VALUES ('h', 'Home', 'home')",
        "INSERT INTO account VALUES ('a', 'short', 'h', 'simulated', 'Main', 'ok', NULL)",
    )
    before = content(data_dir / "bill-collector.db")

    open_and_close(data_dir)

    before["alembic_version"] = [{"version_num": HEAD}]
    before["login_attempt"] = []
    assert content(data_dir / "bill-collector.db") == before
    assert copies(data_dir) == ["bill-collector.before-0004.db"]


def test_the_new_columns_are_read(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    engine = storage.open_database(data_dir)
    repo = storage.Repo(engine)
    assert {place.dismissed for place in repo.list_locations()} == {None}
    assert {bill.total_changed_at for bill in repo.list_bills()} == {None}
    engine.dispose()

    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw, raw:
        raw.execute("UPDATE location SET dismissed = 'balance'")
        raw.execute("UPDATE bill SET total_changed_at = '2026-12-20 08:00:00.000000'")
    engine = storage.open_database(data_dir)
    repo = storage.Repo(engine)
    assert {place.dismissed for place in repo.list_locations()} == {"balance"}
    moment = datetime(2026, 12, 20, 8, tzinfo=UTC)
    assert {bill.total_changed_at for bill in repo.list_bills()} == {moment}
    engine.dispose()


ALLOWED = {
    ("account", "state"): [*storage.AccountState],
    ("location", "dismissed"): ["location", "balance", None],
    ("check_run", "outcome"): [*storage.RunOutcome],
    ("check_run", "category"): [*ErrorCategory, None],
}


@pytest.mark.parametrize(("table", "column"), ALLOWED)
def test_only_known_values_are_stored(tmp_path: Path, table: str, column: str) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    open_and_close(data_dir)

    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw:
        statement = f"UPDATE {table} SET {column} = ?"  # noqa: S608
        for value in ALLOWED[table, column]:
            raw.execute(statement, (value,))
        for unknown in ("unknown", "", "OK"):
            with pytest.raises(sqlite3.IntegrityError, match=f"ck_{table}_{column}"):
                raw.execute(statement, (unknown,))


def test_migrated_tables_have_every_check_and_index_of_the_models(tmp_path: Path) -> None:
    """Rebuilding a table could lose either, and ``compare_metadata`` overlooks checks."""
    open_and_close(tmp_path / "data")

    for table in metadata.sorted_tables:
        [[sql]] = query(tmp_path / "data", f"SELECT sql FROM sqlite_master WHERE name = '{table}'")  # noqa: S608
        for constraint in table.constraints:
            if isinstance(constraint, CheckConstraint):
                assert f"CONSTRAINT {constraint.name} CHECK ({constraint.sqltext})" in str(sql)
        for index in table.indexes:
            found = query(tmp_path / "data", f"PRAGMA index_info('{index.name}')")
            assert [row[2] for row in found] == [column.name for column in index.columns]


@pytest.mark.parametrize("revision", ["0001", "0003"])
def test_an_older_database_is_copied_before_it_is_upgraded(tmp_path: Path, revision: str) -> None:
    data_dir = tmp_path / "data"
    if revision == "0001":
        database_at(data_dir, revision, *FIRST_VERSION)
    else:
        third_version(data_dir)
    before = content(data_dir / "bill-collector.db")

    open_and_close(data_dir)

    assert copies(data_dir) == [f"bill-collector.before-{revision}.db"]
    assert content(data_dir / copies(data_dir)[0]) == before
    # The next start is not an upgrade.
    open_and_close(data_dir)
    assert len(copies(data_dir)) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_the_copy_is_for_the_owner_only(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    previous = os.umask(0)
    try:
        open_and_close(data_dir)
    finally:
        os.umask(previous)
    assert stat.S_IMODE((data_dir / COPY).stat().st_mode) == 0o600


def test_an_earlier_copy_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    monkeypatch.setattr(storage, "_timestamp", lambda: "20261224T101500Z")
    earlier = (COPY, "bill-collector.before-0003.20261224T101500Z.db")
    for name in earlier:
        (data_dir / name).write_bytes(name.encode())

    open_and_close(data_dir)

    third = "bill-collector.before-0003.20261224T101500Z-2.db"
    assert copies(data_dir) == sorted([*earlier, third])
    for name in earlier:
        assert (data_dir / name).read_bytes() == name.encode()
    with closing(sqlite3.connect(data_dir / third)) as raw:
        assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [("0003",)]


def test_the_time_in_the_name_of_a_copy_is_utc() -> None:
    before = datetime.now(UTC).replace(microsecond=0)
    stamp = datetime.strptime(storage._timestamp(), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    assert before <= stamp <= datetime.now(UTC)


def test_nobody_can_write_between_the_copy_and_the_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    refused: list[str] = []

    def back_up_while_somebody_writes(
        source: Path, target: Path, *, unless_in: Sequence[Path]
    ) -> Path:
        kept = backup.back_up(source, target, unless_in=unless_in)
        with closing(sqlite3.connect(source, timeout=0)) as other:
            try:
                other.execute("DELETE FROM bill")
            except sqlite3.OperationalError as error:
                refused.append(str(error))
        return kept

    monkeypatch.setattr(storage, "back_up", back_up_while_somebody_writes)

    open_and_close(data_dir)

    assert refused == ["database is locked"]


def disk_full(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    def fail(path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(backup, "_flush", fail)


def damaged(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw, raw:
        raw.execute("INSERT INTO secret VALUES ('ghost', 'session', x'00', '2026-01-01')")


@pytest.mark.parametrize("breaks", [disk_full, damaged])
def test_without_a_copy_nothing_is_upgraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    breaks: Callable[[pytest.MonkeyPatch, Path], None],
) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    breaks(monkeypatch, data_dir)
    before = content(data_dir / "bill-collector.db")

    with pytest.raises(storage.UpgradeBackupError) as error:
        storage.open_database(data_dir)

    assert "ghost" not in str(error.value)
    assert content(data_dir / "bill-collector.db") == before
    # No copy and nothing partial either.
    assert [p.name for p in data_dir.iterdir() if not p.name.startswith("bill-collector.db")] == []


def test_a_new_database_is_not_copied(tmp_path: Path) -> None:
    open_and_close(tmp_path / "data")
    open_and_close(tmp_path / "data")
    assert copies(tmp_path / "data") == []


def test_a_newer_database_is_refused_without_a_copy(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    database_at(data_dir, "head", "UPDATE alembic_version SET version_num = 'from-the-future'")

    with pytest.raises(CommandError):
        storage.open_database(data_dir)

    assert copies(data_dir) == []


# The column that the upgrade is about to add, so that it fails at the end of every start.
IN_THE_WAY = "ALTER TABLE bill ADD COLUMN total_changed_at DATETIME"


def failed_start(data_dir: Path) -> list[Path]:
    """A start whose upgrade fails, and the copies it named."""
    named: list[Path] = []
    with pytest.raises(OperationalError):
        storage.open_database(data_dir, on_copy=named.append)
    return named


def test_repeated_failed_starts_keep_one_copy(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir, IN_THE_WAY)

    named = [failed_start(data_dir) for _ in range(3)]

    assert named == [[data_dir / COPY]] * 3
    assert copies(data_dir) == [COPY]


def test_one_copy_also_when_changes_were_still_in_the_log(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir, IN_THE_WAY)
    # As a killed process leaves it: what it wrote last is not yet in the main file.
    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as other:
        other.execute("PRAGMA journal_mode=WAL")
        other.execute("UPDATE household SET name = 'Flat' WHERE id = 'h'")
        other.commit()
        failed_start(data_dir)
    failed_start(data_dir)

    assert copies(data_dir) == [COPY]


def test_a_changed_state_is_copied_and_every_earlier_copy_is_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir, IN_THE_WAY)
    monkeypatch.setattr(storage, "_timestamp", lambda: "20261224T101500Z")
    stamped = data_dir / "bill-collector.before-0003.20261224T101500Z.db"
    failed_start(data_dir)

    with closing(sqlite3.connect(data_dir / "bill-collector.db")) as raw, raw:
        raw.execute("UPDATE household SET name = 'Flat' WHERE id = 'h'")
    assert failed_start(data_dir) == [stamped]
    # The same again: the dated copy holds it, although the plain name does not.
    assert failed_start(data_dir) == [stamped]
    assert copies(data_dir) == sorted([COPY, stamped.name])


def test_a_copy_of_another_revision_does_not_count(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    third_version(data_dir)
    scratch = tmp_path / "scratch"
    third_version(scratch)
    backup.back_up(scratch / "bill-collector.db", data_dir / "bill-collector.before-0002.db")

    open_and_close(data_dir)

    assert copies(data_dir) == ["bill-collector.before-0002.db", COPY]


def on_the_local_share(folder: Path) -> Path:
    """The same folder, reached through the administrative share of this computer."""
    drive = folder.resolve().drive
    rest = str(folder.resolve())[len(drive) :]
    return Path(rf"\\127.0.0.1\{drive[:1]}${rest}")


@pytest.mark.skipif(sys.platform != "win32", reason="network paths of Windows")
def test_a_database_on_a_network_folder_is_copied_and_upgraded(tmp_path: Path) -> None:
    third_version(tmp_path / "data")
    shared = on_the_local_share(tmp_path / "data")
    if not os.path.isdir(shared):
        pytest.skip("the administrative share cannot be reached")

    open_and_close(shared)
    backup.back_up(shared / "bill-collector.db", shared / "copy.db")

    assert copies(tmp_path / "data") == [COPY]
    assert query(tmp_path / "data", "SELECT version_num FROM alembic_version") == [(HEAD,)]
    assert (tmp_path / "data" / "copy.db").is_file()
