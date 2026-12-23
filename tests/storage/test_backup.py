import os
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

import pytest

from bill_collector.storage import backup
from bill_collector.storage.backup import BackupError, back_up
from bill_collector.storage.repo import Repo, database_path, open_database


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
        raw.execute("INSERT INTO account VALUES ('a', 'a', 'nobody', 'x', 'x', '{}', 'ok', NULL)")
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
