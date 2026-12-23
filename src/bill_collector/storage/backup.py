"""A copy of the database, also while the application is using it."""

import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path


class BackupError(Exception):
    """The copy could not be made or is not sound; there is no backup."""


def _copy(source: Path, target: Path) -> None:
    """Copy one moment of the database into a single file and check that it is sound."""
    # Read-only, so that a missing database is not created.
    with (
        closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as original,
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


def _publish(temporary: Path, target: Path) -> None:
    """Give the file its final name, unless that name is taken."""
    if sys.platform != "win32":
        # Renaming would replace a file there; a second name for the same file never does.
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise
        except OSError:
            # Not every file system has links. Windows never replaces a file.
            if os.path.lexists(target):
                raise FileExistsError from None
        else:
            return
    temporary.rename(target)


def back_up(source: Path, target: Path) -> None:
    """Write a copy to ``target``, which appears only once it is complete and checked.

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
        _flush(temporary)
        _publish(temporary, target)
    except sqlite3.Error as error:
        raise BackupError("the database could not be read or the copy not written") from error
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(name + suffix).unlink(missing_ok=True)
