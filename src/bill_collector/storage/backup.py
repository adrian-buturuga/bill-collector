"""A copy of the database, also while the application is using it."""

import errno
import filecmp
import glob
import os
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path, PurePath

from bill_collector.files import give_name


class BackupError(Exception):
    """The copy could not be made or is not sound; there is no backup."""


def _read_only_uri(source: PurePath) -> str:
    """The address under which SQLite reads a database without ever creating it."""
    address = source.as_uri()
    # SQLite takes no server name there, but the whole network path after an empty one.
    if not address.startswith("file:///"):
        address = address.replace("file://", "file:////", 1)
    return f"{address}?mode=ro"


def _copy(source: Path, target: Path) -> None:
    """Copy one moment of the database into a single file and check that it is sound."""
    with (
        closing(sqlite3.connect(_read_only_uri(source), uri=True)) as original,
        closing(sqlite3.connect(target)) as copy,
    ):
        original.backup(copy)
        # Otherwise whoever opens the copy would find it split into several files again.
        copy.execute("PRAGMA journal_mode=DELETE").fetchall()
        sound = copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        if not sound or copy.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("the copy is damaged, and so probably is the database")


def _flush(path: Path) -> None:
    with path.open("rb+") as file:
        os.fsync(file.fileno())


def _sync_folder(folder: Path) -> None:
    """Make the names in a folder survive a power cut, where the system has a way to."""
    if sys.platform == "win32":
        return
    try:
        descriptor = os.open(folder, os.O_RDONLY)
    except PermissionError:
        # A folder that may be written but not listed cannot be opened.
        return
    try:
        os.fsync(descriptor)
    except OSError as error:
        # Some file systems cannot sync a folder at all.
        if error.errno != errno.EINVAL:
            raise
    finally:
        os.close(descriptor)


def _same_content(first: Path, second: Path) -> bool:
    try:
        return filecmp.cmp(first, second, shallow=False)
    except OSError:
        return False


def _publish(temporary: Path, target: Path) -> None:
    if not give_name(temporary, target):
        # Between these two lines a file could still appear; nothing better is possible there.
        if os.path.lexists(target):
            raise FileExistsError
        temporary.rename(target)
    _sync_folder(target.parent)


def partial_files(target: Path) -> list[Path]:
    """What killed backups to the same target left behind, or a running one is writing."""
    return sorted(target.parent.glob(f".{glob.escape(target.name)}.*.tmp"))


def back_up(source: Path, target: Path, *, unless_in: Sequence[Path] = ()) -> Path:
    """Write a copy to ``target``, which appears only once it is complete and checked.

    Nothing is written if one of the files ``unless_in`` has exactly the content that the copy
    would have. Returns the file that holds it.

    Raises :class:`FileExistsError` if there is something already, and :class:`BackupError`
    or :class:`OSError` if it did not work. Like the database, the copy is for its owner only.
    """
    if os.path.lexists(target):
        raise FileExistsError
    # Beside the target, because a file can only be renamed within one file system.
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    os.close(descriptor)
    temporary = Path(name)
    try:
        _copy(source, temporary)
        for earlier in unless_in:
            if _same_content(temporary, earlier):
                _sync_folder(earlier.parent)
                return earlier
        _flush(temporary)
        _publish(temporary, target)
        return target
    except sqlite3.Error as error:
        raise BackupError("the database could not be read or the copy not written") from error
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(name + suffix).unlink(missing_ok=True)
