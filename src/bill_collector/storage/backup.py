"""Copies of the database: a backup, also while the application is using it, and its restore."""

import errno
import filecmp
import glob
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from itertools import count
from pathlib import Path, PurePath

from bill_collector.files import give_name
from bill_collector.storage.schema import holds_only_own, known_revisions


class BackupError(Exception):
    """The copy could not be made or is not sound; there is no backup."""


class RefusedError(BackupError):
    """There is no restore, and the data is as it was; the text says why."""


class UnfinishedError(BackupError):
    """The restore failed after it had begun on the old database.

    ``left`` is the copy of the old database that stays in the folder, if there is one, and
    ``restored`` whether the new one has taken its place already.
    """

    def __init__(self, left: Path | None, *, restored: bool = False) -> None:
        """Keep what the message to the owner needs."""
        super().__init__("the restore did not finish")
        self.left = left
        self.restored = restored


_DAMAGED = "it is damaged, or not a database"
_NOT_OURS = "it is not a database of Bill Collector"
# A trigger there would run on the restored data, and could sign a browser in.
_FOREIGN = "it holds a trigger, view, table or index that Bill Collector does not create"
_NEWER = "it was made by a newer version of Bill Collector"
_NOT_COPIED = (
    "it could not be copied into the data folder; check that the file can be read, and that "
    "the folder can be written and has enough space"
)
# What SQLite reports about the system around a file, as opposed to what is in the file.
_OF_THE_SYSTEM = (
    "SQLITE_FULL",
    "SQLITE_IOERR",
    "SQLITE_CANTOPEN",
    "SQLITE_NOMEM",
    "SQLITE_PERM",
    "SQLITE_BUSY",
    "SQLITE_LOCKED",
)
_IN_USE = (
    "a file of the database is in use by another program; close it, also a database viewer "
    "or a running backup, and try again"
)


def _read_only_uri(source: PurePath) -> str:
    """The address under which SQLite reads a database without ever creating it."""
    address = source.as_uri()
    # SQLite takes no server name there, but the whole network path after an empty one.
    if not address.startswith("file:///"):
        address = address.replace("file://", "file:////", 1)
    return f"{address}?mode=ro"


def _is_sound(database: sqlite3.Connection) -> bool:
    if database.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        return False
    return database.execute("PRAGMA foreign_key_check").fetchone() is None


def _copy(source: Path, target: Path) -> None:
    """Copy one moment of the database into a single file and check that it is sound."""
    with (
        closing(sqlite3.connect(_read_only_uri(source), uri=True)) as original,
        closing(sqlite3.connect(target)) as copy,
    ):
        original.backup(copy)
        # Otherwise whoever opens the copy would find it split into several files again.
        copy.execute("PRAGMA journal_mode=DELETE").fetchall()
        if not _is_sound(copy):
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
        if error.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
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


# Restoring
#
# The database keeps its name all the time: the copy that takes its place is prepared beside it
# and renamed over it in one step. Before that step, the old one is copied under a new name, and
# its log is merged into it, so that nothing of it can meet the restored one.


def _beside(database: Path, suffix: str) -> Path:
    return database.with_name(database.name + suffix)


def _temporary_prefix(database: Path) -> str:
    return f".{database.stem}.restore-"


def _temporary(database: Path) -> Path:
    """A new empty file for its owner only, hidden beside the database."""
    descriptor, name = tempfile.mkstemp(
        dir=database.parent, prefix=_temporary_prefix(database), suffix=".tmp"
    )
    os.close(descriptor)
    path = Path(name)
    path.chmod(0o600)
    return path


def _remove_with_sidecars(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        _beside(path, suffix).unlink(missing_ok=True)


def _remove_leftovers(database: Path, source: Path) -> None:
    """What a killed restore left; copies only. No other restore runs at the same time.

    Not the source, or what holds it, even if it looks like one. ``source`` is resolved.
    """
    for path in database.parent.glob(f"{_temporary_prefix(database)}*"):
        if source.is_relative_to(path.resolve()):
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            with suppress(OSError):
                path.unlink()


def _require_a_source(given: Path, source: Path, database: Path) -> None:
    """``source`` is where ``given`` leads."""
    if not source.is_file():
        raise RefusedError("there is no such file")
    # On Windows what was written through a link is logged beside the link.
    log = _beside(given, "-wal")
    if given.is_symlink() and log.is_file() and log.stat().st_size:
        raise RefusedError(
            "it is a link, and there is a log beside the link, not only beside the file it leads "
            "to, so the newest changes could be left out; put a copy of the file and of that log "
            "into one folder, named X and X-wal, and restore X"
        )
    if database.exists() and source.samefile(database):
        raise RefusedError("that is the database that is in use")


def _revision(database: sqlite3.Connection) -> str:
    table = database.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'alembic_version' AND type = 'table'"
    )
    found = []
    if table.fetchone() is not None:
        found = database.execute("SELECT version_num FROM alembic_version").fetchall()
    if len(found) != 1:
        raise RefusedError(_NOT_OURS)
    return str(found[0][0])


def _require_ours(database: sqlite3.Connection) -> None:
    revision = _revision(database)
    # What a later version creates is unknown here; it is refused for its revision.
    if revision in known_revisions() and not holds_only_own(database, revision):
        raise RefusedError(_FOREIGN)


def _take(source: Path, staged: Path) -> None:
    """Make one complete and sound file of the source, which is only read."""
    # Byte by byte: opened as a database, a source with a log would be written beside.
    shutil.copyfile(source, staged)
    for suffix in ("-wal", "-journal"):
        if _beside(source, suffix).is_file():
            shutil.copyfile(_beside(source, suffix), _beside(staged, suffix))
    with closing(sqlite3.connect(staged, isolation_level=None)) as copy:
        # First, so that nothing of a changed database is run.
        _require_ours(copy)
        copy.execute("PRAGMA journal_mode=DELETE").fetchall()
        if not _is_sound(copy):
            raise RefusedError(_DAMAGED)
        # Some damage to the header only shows when something is to be written.
        copy.execute("BEGIN IMMEDIATE")
        copy.execute("DELETE FROM alembic_version")
        copy.execute("ROLLBACK")


def _is_of_the_system(error: sqlite3.Error) -> bool:
    return str(getattr(error, "sqlite_errorname", "")).startswith(_OF_THE_SYSTEM)


def _size(database: Path) -> int:
    parts = (database, _beside(database, "-wal"), _beside(database, "-journal"))
    return sum(part.stat().st_size for part in parts if part.is_file())


def _require_space(source: Path, database: Path) -> None:
    """Refuse at once what would fail half way.

    The new database is there twice at most, the old one with its copies three times.
    """
    needed = 2 * _size(source) + 3 * _size(database) + 1024 * 1024
    if shutil.disk_usage(database.parent).free < needed:
        megabytes = (needed >> 20) + 1
        raise RefusedError(
            f"there is not enough free space in the data folder, where about {megabytes} MB "
            "are needed; free some space and try again"
        )


def _present(database: Path) -> list[Path]:
    """The database and what SQLite keeps beside it, as far as they are there."""
    parts = (database, *(_beside(database, suffix) for suffix in ("-wal", "-shm", "-journal")))
    return [part for part in parts if part.is_file()]


@contextmanager
def _staged(given: Path, database: Path) -> Iterator[Path]:
    """The copy that will be put in place, gone again if it was not. This one gets checked."""
    staged = None
    try:
        try:
            # Once, and for all uses: a link leads to the file that has the log beside it.
            source = given.resolve()
            _require_a_source(given, source, database)
            _remove_leftovers(database, source)
            _require_unused(_present(database))
            _require_space(source, database)
            staged = _temporary(database)
            _take(source, staged)
        except OSError as error:
            raise RefusedError(_NOT_COPIED) from error
        except sqlite3.Error as error:
            if _is_of_the_system(error):
                raise RefusedError(_NOT_COPIED) from error
            raise RefusedError(_DAMAGED) from None
        yield staged
    finally:
        if staged is not None:
            _remove_with_sidecars(staged)


def _require_known_revision(copy: Path) -> None:
    with closing(sqlite3.connect(copy)) as database:
        if _revision(database) not in known_revisions():
            raise RefusedError(_NEWER)


def _finish(copy: Path) -> None:
    """End the web sessions of the copy and see it on disk.

    A backup must not sign in again a browser that was signed out since.
    """
    try:
        with closing(sqlite3.connect(copy)) as database:
            database.execute("PRAGMA journal_mode=DELETE").fetchall()
            with database:
                database.execute("DELETE FROM web_session")
                if database.execute("SELECT 1 FROM web_session").fetchone() is not None:
                    raise RefusedError("a browser would stay signed in")
        _flush(copy)
    except (OSError, sqlite3.Error) as error:
        raise RefusedError(_NOT_COPIED) from error


def _require_unused(paths: Sequence[Path]) -> None:
    """Windows cannot replace a file that is open; find that out before anything changes."""
    if sys.platform != "win32":
        return
    for path in paths:
        try:
            # Renaming a file to its own name fails like replacing it, and changes nothing.
            os.replace(path, path)
        except PermissionError:
            raise RefusedError(_IN_USE) from None


def _merge_log(database: Path) -> bool:
    """Put everything into the main file; whether that file alone is now sound.

    Also how a program that has the database open is noticed, on every system.
    """
    try:
        with closing(sqlite3.connect(database, timeout=0, isolation_level=None)) as old:
            old.execute("PRAGMA locking_mode=EXCLUSIVE")
            if old.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise RefusedError(_IN_USE)
            return _is_sound(old)
    except sqlite3.Error as error:
        if str(error.sqlite_errorname).startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            raise RefusedError(_IN_USE) from None
        if _is_of_the_system(error):
            raise
        return False


def _new_name(database: Path) -> str:
    """The start of a name for the replaced database that neither form of it has yet."""
    stem = f"{database.stem}.before-restore-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    for number in count(1):
        name = stem if number == 1 else f"{stem}-{number}"
        taken = (f"{name}.db", f"{name}-files")
        if not any(os.path.lexists(database.parent / other) for other in taken):
            break
    return name


def _keep_files(database: Path) -> Path:
    """Copy the database and its logs as they are into a new folder, complete once it is there."""
    temporary = Path(
        tempfile.mkdtemp(dir=database.parent, prefix=_temporary_prefix(database), suffix=".tmp")
    )
    try:
        for part in (database, _beside(database, "-wal"), _beside(database, "-journal")):
            if part.is_file():
                shutil.copyfile(part, temporary / part.name)
                (temporary / part.name).chmod(0o600)
                _flush(temporary / part.name)
        _sync_folder(temporary)
        folder = database.parent / f"{_new_name(database)}-files"
        temporary.rename(folder)
    except OSError:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return folder


def _is_as_copied(database: Path, folder: Path) -> bool:
    """Whether the database and its logs are still exactly what the folder holds."""
    for part in (database, _beside(database, "-wal"), _beside(database, "-journal")):
        copy = folder / part.name
        if part.exists() != copy.exists() or (copy.exists() and not _same_content(part, copy)):
            return False
    return True


def _copy_whole(database: Path, target: Path, changed: float | None) -> None:
    """One file under its new name, or nothing."""
    temporary = _temporary(database)
    try:
        shutil.copyfile(database, temporary)
        if changed is not None:
            os.utime(temporary, (changed, changed))
        _flush(temporary)
        _publish(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _keep(database: Path) -> Path:
    """Copy the database that is about to be replaced; one file if it is sound.

    Its files are copied first, because SQLite may drop a log that it cannot make sense of.
    """
    parts = (database, _beside(database, "-wal"))
    changed = max((part.stat().st_mtime for part in parts if part.is_file()), default=None)
    files = _keep_files(database)
    target = database.parent / f"{files.name.removesuffix('-files')}.db"
    try:
        _sync_folder(database.parent)
        if not (database.is_file() and _merge_log(database)):
            return files
        _copy_whole(database, target, changed)
    except RefusedError:
        shutil.rmtree(files, ignore_errors=True)
        raise
    except (OSError, sqlite3.Error) as error:
        left = None
        if target.is_file():
            left = target
        elif not _is_as_copied(database, files):
            left = files
        if left != files:
            shutil.rmtree(files, ignore_errors=True)
        raise UnfinishedError(left) from error
    shutil.rmtree(files, ignore_errors=True)
    return target


def _retire(database: Path) -> Path | None:
    """Keep the database, if there is one; where it was kept."""
    found = _present(database)
    _require_unused(found)
    # The shared memory file holds no data.
    holds_data = any(path.stat().st_size for path in found if not path.name.endswith("-shm"))
    return _keep(database) if holds_data else None


def _clear_beside(database: Path, kept: Path | None) -> None:
    """Leave nothing beside the database that could meet the restored one."""
    log = _beside(database, "-wal")
    # Merged and kept, the log is gone; data in one now was written just now.
    if kept is not None and kept.is_file() and log.is_file() and log.stat().st_size:
        kept.unlink()
        raise RefusedError(_IN_USE)
    for suffix in ("-wal", "-shm", "-journal"):
        _beside(database, suffix).unlink(missing_ok=True)
    _sync_folder(database.parent)


def _replace(staged: Path, database: Path) -> Path | None:
    kept = None
    try:
        kept = _retire(database)
        _clear_beside(database, kept)
        os.replace(staged, database)
    except (OSError, sqlite3.Error) as error:
        raise UnfinishedError(kept) from error
    try:
        _sync_folder(database.parent)
    except OSError as error:
        raise UnfinishedError(kept, restored=True) from error
    return kept


def restore(
    source: Path, database: Path, *, judge: Callable[[Path], None] | None = None
) -> Path | None:
    """Put a copy of ``source`` in the place of ``database``; where the replaced one went.

    ``judge`` sees the copy before anything is changed, may change it, and refuses it by
    raising. The caller makes sure that the application does not run; the folder of the
    database must exist. Web sessions are not restored. Whenever the process ends, the name
    holds either the old database or the restored one.

    Raises :class:`RefusedError` with the data as it was, and :class:`UnfinishedError` if it
    failed later.
    """
    with _staged(source, database) as staged:
        if judge is not None:
            judge(staged)
        # After the judge, which may have more to say about a later version.
        _require_known_revision(staged)
        _finish(staged)
        return _replace(staged, database)
