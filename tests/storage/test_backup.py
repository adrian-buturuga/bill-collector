import errno
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import pytest
from alembic import command
from sqlalchemy import URL

from bill_collector.storage import backup
from bill_collector.storage.backup import (
    BackupError,
    RefusedError,
    UnfinishedError,
    back_up,
    restore,
)
from bill_collector.storage.engine import sqlite_engine
from bill_collector.storage.repo import (
    Repo,
    RunOutcome,
    Stopped,
    WebSession,
    database_path,
    open_database,
)
from bill_collector.storage.schema import migration_config

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    engine = open_database(tmp_path / "data")
    Repo(engine).add_household("Home")
    engine.dispose()
    return database_path(tmp_path / "data")


def names(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as raw:
        return [row[0] for row in raw.execute("SELECT name FROM household")]


def assert_nothing_left(source: Path, *expected: str) -> None:
    assert {path.name for path in source.parent.parent.iterdir()} == {"data", *expected}


def test_copy_is_one_complete_file(source: Path, tmp_path: Path) -> None:
    back_up(source, tmp_path / "copy.db")
    # The header says "no write-ahead log", so a read-only place will do for the copy.
    assert (tmp_path / "copy.db").read_bytes()[18:20] == b"\x01\x01"
    assert names(tmp_path / "copy.db") == ["Home"]
    # Reading it did not split it up either.
    assert_nothing_left(source, "copy.db")
    restored = tmp_path / "restored"
    restored.mkdir()
    (tmp_path / "copy.db").rename(database_path(restored))
    engine = open_database(restored)
    assert [home.name for home in Repo(engine).list_households()] == ["Home"]
    engine.dispose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_copy_is_private(source: Path, tmp_path: Path) -> None:
    previous = os.umask(0)
    try:
        back_up(source, tmp_path / "copy.db")
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / "copy.db").stat().st_mode) == 0o600


def test_damaged_database_gives_no_backup(source: Path, tmp_path: Path) -> None:
    content = bytearray(source.read_bytes())
    # Keep the first page, so that it still passes for a database.
    content[4096:] = b"\xff" * (len(content) - 4096)
    source.write_bytes(content)
    with pytest.raises(BackupError):
        back_up(source, tmp_path / "copy.db")
    assert_nothing_left(source)


def test_content_against_the_rules_gives_no_backup(source: Path, tmp_path: Path) -> None:
    """Readable from end to end, and still not sound."""
    with closing(sqlite3.connect(source)) as raw, raw:
        raw.execute("CREATE TABLE extra (value)")
        raw.execute("INSERT INTO extra VALUES (NULL)")
        raw.execute("PRAGMA writable_schema=ON")
        changed = "CREATE TABLE extra (value NOT NULL)"
        raw.execute("UPDATE sqlite_master SET sql = ? WHERE name = 'extra'", (changed,))
    with pytest.raises(BackupError, match="damaged"):
        back_up(source, tmp_path / "copy.db")
    assert_nothing_left(source)


def test_rows_without_their_parent_give_no_backup(source: Path, tmp_path: Path) -> None:
    with closing(sqlite3.connect(source)) as raw, raw:
        raw.execute("INSERT INTO account VALUES ('a', 'a', 'nobody', 'x', 'x', 'ok', NULL)")
    with pytest.raises(BackupError, match="damaged"):
        back_up(source, tmp_path / "copy.db")
    assert_nothing_left(source)


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    source = database_path(tmp_path / "data")
    with pytest.raises(BackupError):
        back_up(source, tmp_path / "copy.db")
    assert not source.exists()
    assert_nothing_left(source)


@pytest.mark.parametrize("links", [True, False])
def test_file_that_appears_meanwhile_is_kept(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, links: bool
) -> None:
    target = tmp_path / "copy.db"

    def flush(path: Path) -> None:
        target.write_text("precious")

    def link(old: Path, new: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(backup, "_flush", flush)
    if not links:
        monkeypatch.setattr(os, "link", link)
    with pytest.raises(FileExistsError):
        back_up(source, target)
    assert target.read_text() == "precious"
    assert_nothing_left(source, "copy.db")


def test_file_system_without_links(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(old: Path, new: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "link", link)
    back_up(source, tmp_path / "copy.db")
    assert names(tmp_path / "copy.db") == ["Home"]
    assert_nothing_left(source, "copy.db")


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        (
            PureWindowsPath(r"\\server\share\a b#%ă\x.db"),
            "file:////server/share/a%20b%23%25%C4%83/x.db",
        ),
        (PureWindowsPath(r"\\127.0.0.1\C$\x?.db"), "file:////127.0.0.1/C%24/x%3F.db"),
        (PureWindowsPath(r"C:\a b#%ă\x.db"), "file:///C:/a%20b%23%25%C4%83/x.db"),
        (PurePosixPath("/a b#?%ă/x.db"), "file:///a%20b%23%3F%25%C4%83/x.db"),
    ],
)
def test_the_address_of_the_source_names_no_server(path: PurePath, uri: str) -> None:
    assert backup._read_only_uri(path) == f"{uri}?mode=ro"


# Windows allows no question mark in a name.
ODD = "a b # % ă" if sys.platform == "win32" else "a b # ? % ă"


def test_a_path_with_characters_that_mean_something_in_an_address(tmp_path: Path) -> None:
    folder = tmp_path / ODD
    engine = open_database(folder)
    Repo(engine).add_household("Home")
    engine.dispose()

    back_up(database_path(folder), folder / "copy.db")

    assert names(folder / "copy.db") == ["Home"]


def _fsynced_folders(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[bool]:
    """For every sync of a folder, whether the file had its name by then."""
    seen: list[bool] = []
    real = os.fsync

    def fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            seen.append(target.exists())
        real(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    return seen


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot sync a folder")
def test_the_folder_is_synced_once_the_copy_has_its_name(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _fsynced_folders(monkeypatch, tmp_path / "copy.db")
    back_up(source, tmp_path / "copy.db")
    assert seen == [True]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot sync a folder")
@pytest.mark.parametrize(
    ("code", "accepted"),
    [
        (errno.EINVAL, True),
        (errno.ENOTSUP, True),
        (errno.ENOSYS, True),
        (errno.EIO, False),
    ],
)
def test_a_folder_that_cannot_be_synced(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, accepted: bool
) -> None:
    real = os.fsync

    def fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(code, "no")
        real(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    if accepted:
        back_up(source, tmp_path / "copy.db")
    else:
        with pytest.raises(OSError, match="no"):
            back_up(source, tmp_path / "copy.db")


def test_no_second_copy_of_the_same_state(source: Path, tmp_path: Path) -> None:
    first = back_up(source, tmp_path / "first.db")

    again = back_up(source, tmp_path / "second.db", unless_in=[tmp_path / "none", first])

    assert (first, again) == (tmp_path / "first.db", first)
    assert_nothing_left(source, "first.db")

    with closing(sqlite3.connect(source)) as raw, raw:
        raw.execute("UPDATE household SET name = 'Flat'")
    assert back_up(source, tmp_path / "second.db", unless_in=[first]) == tmp_path / "second.db"
    assert names(tmp_path / "second.db") == ["Flat"]


# Restoring


SIDECARS = ("-wal", "-shm", "-journal")


def data_files(folder: Path) -> dict[str, bytes]:
    found = (path for path in folder.rglob("*") if path.is_file())
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in found}


def left_with_a_log(database: Path, name: str) -> None:
    """A database as a killed process leaves it: the last change is only in the log."""
    script = (
        "import os, sqlite3, sys\n"
        "raw = sqlite3.connect(sys.argv[1])\n"
        "raw.execute('PRAGMA journal_mode=WAL')\n"
        "raw.execute('UPDATE household SET name = ?', (sys.argv[2],))\n"
        "raw.commit()\n"
        "os._exit(1)\n"
    )
    command = [sys.executable, "-c", script, str(database), name]
    subprocess.run(command, check=False, timeout=60)
    assert database.with_name(database.name + "-wal").stat().st_size > 0


def seen(database: Path, scratch: Path) -> list[str]:
    """The households in a database and its log, read from a copy so that nothing changes."""
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir()
    for suffix in ("", "-wal", "-journal"):
        part = database.with_name(database.name + suffix)
        if part.exists():
            shutil.copyfile(part, scratch / part.name)
    return names(scratch / database.name)


@pytest.fixture
def backup_file(source: Path, tmp_path: Path) -> Path:
    """A backup that holds "restored", while the database itself has moved on."""
    with closing(sqlite3.connect(source)) as raw, raw:
        raw.execute("UPDATE household SET name = 'restored'")
    target = back_up(source, tmp_path / "backup.db")
    left_with_a_log(source, "current")
    return target


def test_restore_keeps_the_replaced_database(
    source: Path, backup_file: Path, tmp_path: Path
) -> None:
    given = backup_file.read_bytes()

    kept = restore(backup_file, source)

    assert kept is not None and kept.parent == source.parent
    assert kept.name.startswith("bill-collector.before-restore-") and kept.suffix == ".db"
    # Complete by itself, with what was only in the log.
    assert names(kept) == ["current"] and kept.read_bytes()[18:20] == b"\x01\x01"
    assert names(source) == ["restored"]
    assert {path.name for path in source.parent.iterdir()} == {source.name, kept.name}
    assert backup_file.read_bytes() == given


def test_restore_into_nothing(backup_file: Path, tmp_path: Path) -> None:
    database = tmp_path / "new" / "bill-collector.db"
    database.parent.mkdir()
    assert restore(backup_file, database) is None
    assert names(database) == ["restored"]
    assert [path.name for path in database.parent.iterdir()] == [database.name]


def test_restore_ends_the_sessions_of_the_backup(source: Path, tmp_path: Path) -> None:
    engine = open_database(source.parent)
    repo = Repo(engine)
    repo.create_admin("hash", NOW)
    assert repo.add_session(WebSession("token", "csrf", NOW, NOW), "hash")
    engine.dispose()
    copy = back_up(source, tmp_path / "backup.db")

    restore(copy, source)

    with closing(sqlite3.connect(source)) as raw:
        assert raw.execute("SELECT count(*) FROM web_session").fetchone() == (0,)
        assert raw.execute("SELECT password_hash FROM admin").fetchone() == ("hash",)


def test_restore_reads_the_log_of_the_source_and_leaves_it(source: Path, tmp_path: Path) -> None:
    """A database that somebody copied by hand, with its log."""
    left_with_a_log(source, "logged")
    database = tmp_path / "new" / "bill-collector.db"
    database.parent.mkdir()
    before = data_files(source.parent)

    restore(source, database)

    assert names(database) == ["logged"] and data_files(source.parent) == before


def test_a_read_only_source_in_a_read_only_folder(
    source: Path, backup_file: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "medium"
    folder.mkdir()
    backup_file.rename(folder / "backup.db")
    (folder / "backup.db").chmod(0o400)
    folder.chmod(0o500)
    try:
        restore(folder / "backup.db", source)
    finally:
        folder.chmod(0o700)
        (folder / "backup.db").chmod(0o600)
    assert names(source) == ["restored"]
    with source.open("rb+"):
        pass


@pytest.mark.parametrize(
    "content",
    [b"", b"this is not a database at all" * 100, None],
    ids=["empty", "garbage", "cut short"],
)
def test_a_useless_source_is_refused(
    source: Path, backup_file: Path, content: bytes | None
) -> None:
    whole = backup_file.read_bytes()
    backup_file.write_bytes(whole[: len(whole) // 2] if content is None else content)
    before = data_files(source.parent)
    with pytest.raises(RefusedError):
        restore(backup_file, source)
    assert data_files(source.parent) == before


@pytest.mark.parametrize("what", ["nothing", "folder", "itself"])
def test_a_source_that_is_none_is_refused(source: Path, tmp_path: Path, what: str) -> None:
    given = {"nothing": tmp_path / "none", "folder": tmp_path, "itself": source}[what]
    before = data_files(source.parent)
    with pytest.raises(RefusedError):
        restore(given, source)
    assert data_files(source.parent) == before


def test_what_the_judge_refuses_is_not_restored(source: Path, backup_file: Path) -> None:
    before = data_files(source.parent)

    def judge(copy: Path) -> None:
        # What will be put in place, not the source, which may change meanwhile.
        assert copy != backup_file and names(copy) == ["restored"]
        raise LookupError("no")

    with pytest.raises(LookupError):
        restore(backup_file, source, judge=judge)
    assert data_files(source.parent) == before


@pytest.mark.parametrize("holding", ["a connection", "a file"])
def test_a_database_in_use_is_left_alone(source: Path, backup_file: Path, holding: str) -> None:
    if holding == "a file" and sys.platform != "win32":
        pytest.skip("only Windows cannot replace an open file")
    with closing(sqlite3.connect(source)) as other, source.open("rb") as file:
        other.execute("SELECT * FROM household").fetchall()
        if holding == "a file":
            other.close()
        else:
            file.close()
        before = sorted(path.name for path in source.parent.iterdir())
        with pytest.raises(RefusedError, match="in use"):
            restore(backup_file, source)
        assert sorted(path.name for path in source.parent.iterdir()) == before
    assert names(source) == ["current"]


@pytest.mark.parametrize("main", [b"no database" * 1000, None], ids=["damaged", "missing"])
def test_the_files_of_a_broken_database_are_kept(
    source: Path, backup_file: Path, main: bytes | None
) -> None:
    """Nothing can be made of them here, and they must not meet the restored one."""
    log = source.with_name(source.name + "-wal")
    logged = log.read_bytes()
    if main is None:
        source.unlink()
    else:
        source.write_bytes(main)

    kept = restore(backup_file, source)

    assert kept is not None and kept.is_dir() and kept.name.endswith("-files")
    expected = {log.name: logged} | ({} if main is None else {source.name: main})
    assert data_files(kept) == expected
    assert names(source) == ["restored"]
    assert {path.name for path in source.parent.iterdir()} == {source.name, kept.name}


def test_restoring_twice_keeps_both(source: Path, backup_file: Path) -> None:
    first = restore(backup_file, source)
    second = restore(backup_file, source)
    assert first is not None and second is not None and first != second
    assert names(first) == ["current"] and names(second) == ["restored"]


def test_leftovers_of_a_killed_restore_are_removed(source: Path, backup_file: Path) -> None:
    (source.parent / ".bill-collector.restore-abc.tmp").write_bytes(b"half")
    folder = source.parent / ".bill-collector.restore-def.tmp"
    folder.mkdir()
    (folder / "bill-collector.db").write_bytes(b"half")
    restore(backup_file, source)
    assert not list(source.parent.glob(".bill-collector.*"))


def test_the_restored_file_is_as_private_as_a_new_one(
    source: Path, backup_file: Path, tmp_path: Path
) -> None:
    def rights(path: Path) -> str:
        if sys.platform != "win32":
            return oct(stat.S_IMODE(path.stat().st_mode))
        command = ["icacls", str(path)]
        done = subprocess.run(command, capture_output=True, text=True, check=True)
        return done.stdout.replace(str(path), "")

    new = rights(source)
    # However open the backup is.
    backup_file.chmod(0o666)
    previous = os.umask(0)
    try:
        restore(backup_file, source)
    finally:
        os.umask(previous)
    assert rights(source) == new


# Ends itself before the file operation or SQL statement with the given number.
KILLED = """
import os, sqlite3, sys
from pathlib import Path
from bill_collector.storage.backup import restore

left = int(sys.argv[3])

def step(*_):
    global left
    left -= 1
    if left == 0:
        os._exit(9)

connect = sqlite3.connect

def traced(*args, **kwargs):
    connection = connect(*args, **kwargs)
    connection.set_trace_callback(step)
    return connection

sqlite3.connect = traced
WATCHED = {"open", "shutil.copyfile", "shutil.rmtree", "sqlite3.connect"}
sys.addaudithook(
    lambda event, args: step() if event in WATCHED or event.startswith("os.") else None
)
restore(Path(sys.argv[1]), Path(sys.argv[2]))
"""


@pytest.mark.parametrize("state", ["healthy", "damaged"])
def test_a_kill_at_any_step(source: Path, backup_file: Path, tmp_path: Path, state: str) -> None:
    """The name always holds the old database or the restored one, and nothing is lost."""
    log = source.with_name(source.name + "-wal")
    if state == "damaged":
        source.write_bytes(b"no database" * 1000)
    old = {source.name: source.read_bytes(), log.name: log.read_bytes()}
    saved = tmp_path / "saved"
    shutil.copytree(source.parent, saved)
    for number in range(1, 500):
        shutil.rmtree(source.parent)
        shutil.copytree(saved, source.parent)
        command = [sys.executable, "-c", KILLED, str(backup_file), str(source), str(number)]
        code = subprocess.run(command, check=False, timeout=60).returncode
        if code == 0:
            break
        assert code == 9
        assert_old_or_restored(source, old, tmp_path / "scratch", state)
        # The next try works, whatever the killed one left behind.
        restore(backup_file, source)
        assert names(source) == ["restored"]
    assert number > 20 and names(source) == ["restored"]


def assert_old_or_restored(source: Path, old: dict[str, bytes], scratch: Path, state: str) -> None:
    assert source.is_file()
    folders = [path for path in source.parent.glob("*.before-restore-*-files") if path.is_dir()]
    if state == "damaged":
        # The old files are still where they were, or a whole copy of them is beside.
        in_place = all(
            (source.parent / name).exists() and (source.parent / name).read_bytes() == content
            for name, content in old.items()
        )
        if not in_place:
            assert any(data_files(folder) == old for folder in folders)
        if source.read_bytes() != old[source.name]:
            assert seen(source, scratch) == ["restored"]
        return
    found = seen(source, scratch)
    assert found in (["current"], ["restored"])
    if found == ["restored"]:
        kept = list(source.parent.glob("*.before-restore-*Z.db"))
        assert [names(path) for path in kept] == [["current"]]


def test_the_kept_database_has_the_date_of_its_last_change(source: Path, backup_file: Path) -> None:
    """The owner tells the copies apart by it."""
    then = datetime(2026, 11, 5, 14, 30, tzinfo=UTC).timestamp()
    for path in source.parent.iterdir():
        os.utime(path, (then, then))
    kept = restore(backup_file, source)
    assert kept is not None and kept.stat().st_mtime == then


# Damage, lack of space and other things that go wrong


def with_header_byte(database: Path, offset: int, value: int) -> None:
    content = bytearray(database.read_bytes())
    content[offset] = value
    database.write_bytes(content)


# Each of these SQLite reports as a fault of the operation, not of the file.
@pytest.mark.parametrize(("offset", "value"), [(18, 9), (47, 255)], ids=["write format", "schema"])
def test_a_source_with_a_damaged_header_is_called_damaged(
    source: Path, backup_file: Path, offset: int, value: int
) -> None:
    with_header_byte(backup_file, offset, value)
    before = data_files(source.parent)
    with pytest.raises(RefusedError, match="damaged"):
        restore(backup_file, source)
    assert data_files(source.parent) == before


@pytest.mark.parametrize(("offset", "value"), [(18, 9), (47, 255)], ids=["write format", "schema"])
def test_a_database_with_a_damaged_header_can_be_replaced(
    source: Path, backup_file: Path, offset: int, value: int
) -> None:
    with_header_byte(source, offset, value)
    old = {name: data for name, data in data_files(source.parent).items() if "-shm" not in name}

    kept = restore(backup_file, source)

    assert kept is not None and kept.is_dir() and data_files(kept) == old
    assert names(source) == ["restored"]
    assert {path.name for path in source.parent.iterdir()} == {source.name, kept.name}


def test_without_enough_space_nothing_is_started(
    source: Path, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = shutil.disk_usage(source.parent)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=1000))
    before = data_files(source.parent)
    with pytest.raises(RefusedError, match="free space"):
        restore(backup_file, source)
    assert data_files(source.parent) == before


def full(*args: object, **kwargs: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def nth_fails(monkeypatch: pytest.MonkeyPatch, module: object, name: str, number: int) -> None:
    real = getattr(module, name)
    calls = []

    def call(*args: object, **kwargs: object) -> object:
        calls.append(args)
        if len(calls) == number:
            full()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, call)


@pytest.mark.parametrize("number", range(1, 7))
@pytest.mark.parametrize(
    ("module", "name"),
    [(shutil, "copyfile"), (os, "replace"), (os, "rename"), (backup, "_flush")],
    ids=["copy", "replace", "rename", "flush"],
)
def test_a_failure_leaves_nothing_that_it_does_not_name(
    source: Path,
    backup_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    name: str,
    number: int,
) -> None:
    nth_fails(monkeypatch, module, name, number)
    left = None
    try:
        restore(backup_file, source)
    except RefusedError:
        assert names_in(source.parent) <= {source.name, f"{source.name}-wal", f"{source.name}-shm"}
    except UnfinishedError as error:
        left = error.left
    except OSError:
        pytest.fail("the error does not say what is left")
    else:
        return
    assert not list(source.parent.glob(".*"))
    others = {entry for entry in names_in(source.parent) if not entry.startswith(source.name)}
    assert others == (set() if left is None else {left.name})
    assert names(source) in (["current"], ["restored"]) or seen(source, source.parents[1] / "s")


def names_in(folder: Path) -> set[str]:
    return {path.name for path in folder.iterdir()}


@pytest.mark.parametrize(
    ("code", "kept"),
    [("SQLITE_FULL", False), ("SQLITE_IOERR_WRITE", False), ("SQLITE_ERROR", True)],
)
def test_only_a_fault_of_the_file_counts_as_damage(
    source: Path, backup_file: Path, monkeypatch: pytest.MonkeyPatch, code: str, kept: bool
) -> None:
    real = backup._is_sound
    calls = []

    def check(database: sqlite3.Connection) -> bool:
        calls.append(database)
        # The first is that of the source.
        if len(calls) == 1:
            return real(database)
        error = sqlite3.OperationalError("no")
        error.sqlite_errorname = code
        raise error

    monkeypatch.setattr(backup, "_is_sound", check)
    if kept:
        folder = restore(backup_file, source)
        assert folder is not None and folder.is_dir() and names(source) == ["restored"]
    else:
        with pytest.raises(UnfinishedError):
            restore(backup_file, source)
        assert seen(source, source.parents[1] / "scratch") == ["current"]


def symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this user may not create symbolic links")


def test_a_link_with_a_log_of_its_own_is_refused(
    source: Path, backup_file: Path, tmp_path: Path
) -> None:
    """A log beside the link belongs to what was written through the link."""
    link = tmp_path / "link.db"
    symlink(link, backup_file)
    link.with_name("link.db-wal").write_bytes(b"newest changes")
    before = data_files(source.parent)
    with pytest.raises(RefusedError, match="beside the link"):
        restore(link, source)
    assert data_files(source.parent) == before
    # An empty one holds nothing.
    link.with_name("link.db-wal").write_bytes(b"")
    restore(link, source)
    assert names(source) == ["restored"]


def test_a_link_to_a_source_is_followed_to_its_log(source: Path, tmp_path: Path) -> None:
    left_with_a_log(source, "logged")
    symlink(tmp_path / "link.db", source)
    database = tmp_path / "new" / "bill-collector.db"
    database.parent.mkdir()
    restore(tmp_path / "link.db", database)
    assert names(database) == ["logged"]


@pytest.mark.parametrize("linked", [False, True], ids=["direct", "through a link"])
def test_a_source_among_the_leftovers_is_not_removed(
    source: Path, backup_file: Path, linked: bool
) -> None:
    leftover = source.parent / ".bill-collector.restore-aa.tmp"
    leftover.mkdir()
    given = leftover / "bill-collector.db"
    backup_file.rename(given)
    if linked:
        symlink(source.parents[1] / "link.db", given)
        given = source.parents[1] / "link.db"

    restore(given, source)

    assert names(source) == ["restored"] and names(given) == ["restored"]


def test_the_judge_may_change_the_copy(source: Path, backup_file: Path) -> None:
    def judge(copy: Path) -> None:
        with closing(sqlite3.connect(copy)) as raw, raw:
            raw.execute("UPDATE household SET name = 'judged'")

    restore(backup_file, source, judge=judge)
    assert names(source) == ["judged"] and names(backup_file) == ["restored"]


# What a restored database may hold

REVISIONS = ["0001", "0002", "0003", "0004", "0005"]
A_SESSION = (
    "INSERT INTO web_session VALUES ('planted', 'csrf', '2026-12-23 08:00:00.000000', "
    "'2026-12-23 08:00:00.000000')"
)


def change(database: Path, *statements: str) -> None:
    with closing(sqlite3.connect(database)) as raw, raw:
        for statement in statements:
            raw.execute(statement)


def database_at(folder: Path, revision: str) -> Path:
    """A database as the revisions up to this one leave it."""
    folder.mkdir()
    database = database_path(folder)
    engine = sqlite_engine(URL.create("sqlite", database=str(database)))
    config = migration_config()
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
    engine.dispose()
    return database


def restored_into(source: Path, tmp_path: Path) -> Path:
    target = tmp_path / "restored"
    target.mkdir()
    restore(source, database_path(target))
    return database_path(target)


@pytest.mark.parametrize("revision", REVISIONS)
def test_every_revision_is_restored_with_what_sqlite_adds(tmp_path: Path, revision: str) -> None:
    source = database_at(tmp_path / "old", revision)
    change(
        source,
        "INSERT INTO household (id, name, slug) VALUES ('h', 'Home', 'home')",
        "ANALYZE",
        # The table of row numbers stays after the table that caused it.
        "CREATE TABLE numbered (id INTEGER PRIMARY KEY AUTOINCREMENT)",
        "DROP TABLE numbered",
    )
    assert names(restored_into(source, tmp_path)) == ["Home"]


def test_a_database_upgraded_revision_by_revision_is_restored(tmp_path: Path) -> None:
    database_at(tmp_path / "old", "0001")
    open_database(tmp_path / "old").dispose()
    restored_into(database_path(tmp_path / "old"), tmp_path)


FOREIGN = {
    "a trigger that plants a session": [
        "CREATE TRIGGER t AFTER DELETE ON web_session BEGIN " + A_SESSION + "; END",
        A_SESSION,
    ],
    "a trigger on the administrator": [
        "CREATE TRIGGER t AFTER UPDATE ON admin BEGIN DELETE FROM household; END"
    ],
    "a view": ["CREATE VIEW v AS SELECT * FROM household"],
    "a view in the place of a table": [
        "ALTER TABLE web_session RENAME TO hidden",
        "CREATE VIEW web_session AS SELECT * FROM hidden",
    ],
    "another table": ["CREATE TABLE evil (value)"],
    "another index": ["CREATE INDEX evil ON bill (number)"],
    "a virtual table": ["CREATE VIRTUAL TABLE evil USING fts5 (value)"],
    "a virtual table with one of our names": [
        "DROP TABLE meta",
        "CREATE VIRTUAL TABLE meta USING fts5 (key, value)",
    ],
    "a table that only a later revision has, as an index": [
        "CREATE INDEX web_session_csrf ON web_session (csrf_token)"
    ],
}


@pytest.mark.parametrize("what", FOREIGN)
def test_a_database_that_holds_something_else_is_refused(
    source: Path, backup_file: Path, what: str
) -> None:
    change(backup_file, *FOREIGN[what])
    before = data_files(source.parent)
    with pytest.raises(RefusedError, match="Bill Collector does not create"):
        restore(backup_file, source)
    assert data_files(source.parent) == before


def test_nothing_of_a_foreign_database_is_run(
    source: Path, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    change(backup_file, *FOREIGN["a trigger on the administrator"])
    run: list[str] = []
    connect = sqlite3.connect

    def traced(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection: sqlite3.Connection = connect(*args, **kwargs)  # type: ignore[call-overload]
        if ".restore-" in str(args[0]):
            connection.set_trace_callback(run.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    with pytest.raises(RefusedError):
        restore(backup_file, source, judge=lambda copy: run.append("judged"))
    assert all(statement.startswith("SELECT") for statement in run), run


def test_a_newer_revision_is_refused_without_a_judge_too(source: Path, backup_file: Path) -> None:
    change(backup_file, "UPDATE alembic_version SET version_num = '9999'")
    with pytest.raises(RefusedError, match="newer version"):
        restore(backup_file, source)


def test_a_session_that_outlives_the_deletion_stops_the_restore(
    source: Path, backup_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    change(backup_file, *FOREIGN["a trigger that plants a session"])
    # Were such a trigger ever let through, the session must still not be restored.
    monkeypatch.setattr(backup, "holds_only_own", lambda database, revision: True)
    before = data_files(source.parent)
    with pytest.raises(RefusedError, match="signed in"):
        restore(backup_file, source)
    assert data_files(source.parent) == before


def test_a_restore_brings_back_the_notes_about_services(tmp_path: Path) -> None:
    engine = open_database(tmp_path / "data")
    repo = Repo(engine)
    home = repo.add_household("Home")
    account = repo.add_account(home.id, "vodafone", "Phone").id
    repo.save_locations(
        account, [], NOW, unique_locations=True, service="1", other_accounts=("700222222",)
    )
    run = repo.start_run(account, NOW)
    why = Stopped("action_required", "service_taken", "another")
    repo.finish_run(run, RunOutcome.FAILED, why.category, 0, NOW, stopped=why)
    engine.dispose()
    back_up(database_path(tmp_path / "data"), tmp_path / "copy.db")

    (tmp_path / "restored").mkdir()
    restore(tmp_path / "copy.db", database_path(tmp_path / "restored"))

    engine = open_database(tmp_path / "restored")
    records = Repo(engine).read_records()
    engine.dispose()
    assert records.stopped == {account: why}
    assert records.bindings == {account: frozenset({"1"})}
    assert records.other_accounts == {account: ("700222222",)}
