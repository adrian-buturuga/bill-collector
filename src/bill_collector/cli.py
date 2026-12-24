"""The ``bill-collector`` command: runs the application and looks after its key and data.

Exit codes: 0 when done, 2 for something the owner can put right, which is explained, and 1
for anything unexpected.
"""

import argparse
import io
import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from importlib.metadata import version
from ipaddress import ip_address
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

from alembic.util import CommandError
from filelock import FileLock, Timeout
from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy import URL
from sqlalchemy.exc import DatabaseError

import asyncio

from bill_collector.attempts import Attempts
from bill_collector.config import Settings
from bill_collector.connectors.registry import Registry
from bill_collector.files import is_short_lived
from bill_collector.logs import configure_logging
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.serving import (
    CannotListenError,
    StoppedUnexpectedlyError,
    StopSignals,
    serve_together,
)
from bill_collector.storage.backup import (
    BackupError,
    RefusedError,
    UnfinishedError,
    back_up,
    copy_to_read,
    partial_files,
    restore,
)
from bill_collector.storage.engine import sqlite_engine
from bill_collector.storage.repo import (
    DATABASE_ID,
    VAULT_MARKER,
    NewerDatabaseError,
    Repo,
    UpgradeBackupError,
    database_path,
    open_database,
    partial_upgrade_copies,
    private_folder,
    require_known_revision,
)
from bill_collector.vault import (
    KeychainError,
    Vault,
    VaultError,
    check_key,
    check_keychain,
    current_user,
    decode_key,
    generate_key,
    is_free,
    is_mounted_secret,
    load_or_create_key,
    read_key_file,
    rotate_keychain_key,
    write_key_file,
)
from bill_collector.web.app import Services, create_app, server_config
from bill_collector.web.auth import new_setup_token

_log = logging.getLogger(__name__)

_LOCK = "bill-collector.lock"
_UNCHANGED = "Nothing was changed."

_ROTATE_HELP = """\
Replace the encryption key and encrypt all saved sign-in data with the new one.

With the key in the system keychain, no option is needed. With a key file, the new key is
written to another file, and afterwards the setting has to name that one. Never go back to a key
that was replaced: somebody may have it.
"""
_RESET_HELP = """\
Delete all saved passwords and sessions and start with a new key.

For when the key is lost. Every provider account then has to be signed in again; bills,
addresses and history are kept. It is also the way to move an installation from a key file
to the system keychain: remove BILL_COLLECTOR_KEY_FILE from the settings first.
"""
_BACKUP_HELP = """\
Copy the database, also while the application runs. The key is not in the copy.

A backup that is killed half way can leave a hidden, partial file beside the target, named like
it with a dot in front and .tmp at the end. It holds bill data, so delete it.
"""
_RESTORE_HELP = """\
Put a backup, or another copy of the database, in the place of the database. The application
must be stopped.

The database that is replaced is kept beside it under a new name. Every browser is signed out,
and the password for the page is the one from the backup. The key is not changed: it must be the
one that opens the saved passwords in the backup.

--without-passwords is for a backup whose key is gone. The bills come back, and the passwords
and sessions of the providers are left out.
"""
_NEW_KEY = 'A key file is made with "bill-collector create-key --out PATH".'
_CONTAINER_STEPS = "The comments in compose.yaml give the steps for Docker."


_AS_A_LIST = 'as a list: ["one", "two"].'
# The settings that hold several values.
_WRITTEN_AS = {
    "allowed_hosts": _AS_A_LIST,
    "trusted_proxies": _AS_A_LIST,
    "providers": "as names with commas between them, or none.",
}


class Problem(Exception):
    """Something the owner can put right; the text says how and contains no secret."""


def now() -> datetime:
    """The time in UTC."""
    return datetime.now(UTC)


# Talking to the owner


def _say(text: str = "") -> None:
    print(text, flush=True)


def _complain(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def _confirm(args: argparse.Namespace, explanation: str, phrase: str = "yes") -> None:
    """Explain what is about to happen and go on only if the owner agrees."""
    _say(explanation)
    if args.yes:
        return
    answer = ""
    if sys.stdin is not None and sys.stdin.isatty():
        with suppress(EOFError):
            answer = input(f'Type "{phrase}" to go on: ').strip()
    if not answer:
        raise Problem(
            f"This needs a confirmation. Run it in a terminal, or add --yes. {_UNCHANGED}"
        )
    if answer != phrase:
        raise Problem(f"Not confirmed. {_UNCHANGED}")


# The data


@contextmanager
def _database(settings: Settings, *, create: bool = False) -> Iterator[Repo]:
    """The database, up to date and with no other process allowed to change it."""
    _require_database(settings, create)
    with _locked(settings), _engine(settings) as repo:
        yield repo


@contextmanager
def _locked(settings: Settings) -> Iterator[None]:
    """The data folder, made if needed, with no other process allowed to change it."""
    try:
        folder = private_folder(settings.data_dir)
        lock = FileLock(
            folder / _LOCK,
            timeout=0,
            mode=0o600,
            # A file that merely exists would still lock us out after a crash.
            preserve_lock_file=True,
        )
        lock.acquire()
    except Timeout:
        raise Problem(
            f"bill-collector is already running with this data folder. Stop it first. {_UNCHANGED}"
        ) from None
    except (OSError, NotImplementedError) as error:
        raise _unusable_folder(settings, error) from error
    try:
        yield
    finally:
        lock.release()


def _require_database(settings: Settings, create: bool) -> None:
    try:
        exists = database_path(settings.data_dir).is_file()
    except OSError as error:
        raise _unusable_folder(settings, error) from error
    if not exists and not create:
        raise Problem(
            f"There is no database in {settings.data_dir}. If it is somewhere else, "
            "set BILL_COLLECTOR_DATA_DIR to its folder."
        )


def _unusable_folder(settings: Settings, error: Exception) -> Problem:
    return Problem(
        f"The data folder {settings.data_dir} cannot be used ({type(error).__name__}). It must "
        f"belong to {current_user()}. BILL_COLLECTOR_DATA_DIR chooses another folder."
    )


def _say_where_the_copy_is(copy: Path) -> None:
    _say(f"The database is being updated. A copy of it as it was is in {copy}")


@contextmanager
def _engine(settings: Settings) -> Iterator[Repo]:
    # The lock is held, so no start is writing one of these now.
    for path in partial_upgrade_copies(settings.data_dir):
        _say(
            f"Note: {path} was left by an interrupted start and holds bill data and saved "
            "passwords (encrypted). Please delete it."
        )
    try:
        engine = open_database(settings.data_dir, on_copy=_say_where_the_copy_is)
    except CommandError as error:
        raise Problem(
            "The database was made by a newer version of bill-collector. "
            "Install that version again, or a later one."
        ) from error
    except UpgradeBackupError as error:
        raise Problem(
            f"The database in {settings.data_dir} was not updated, because a copy of it could "
            f"not be made first. {_UNCHANGED} Free some disk space, check that the folder can be "
            "written, and start again. If that does not help, the database may be damaged and "
            "needs a backup."
        ) from error
    except OSError as error:
        raise _unusable_folder(settings, error) from error
    except DatabaseError as error:
        raise Problem(
            f"The database in {settings.data_dir} cannot be opened. The disk may be full, "
            "another program may be using it, or it is damaged and needs a backup."
        ) from error
    try:
        yield Repo(engine)
    finally:
        engine.dispose()


def _in_container(settings: Settings) -> bool:
    """Whether files that are not mounted from outside disappear with this process."""
    is_secret = settings.key_file is not None and is_mounted_secret(settings.key_file)
    return settings.in_container or is_secret


def _advice(settings: Settings, repo: Repo, error: VaultError) -> str:
    """How to go on when the key cannot be used."""
    if repo.get_meta(VAULT_MARKER) is None:
        if settings.key_file is not None and os.path.isfile(settings.key_file):
            return "Nothing is encrypted yet, so another key file will do as well."
        return f"{_NEW_KEY} {_CONTAINER_STEPS}" if _in_container(settings) else _NEW_KEY
    if isinstance(error, KeychainError):
        # Whether the key is lost is not known, so this is no moment to suggest giving it up.
        return f"{_UNCHANGED} Try again when the system keychain can be used."
    texts = ["Nothing is lost if the right key is still somewhere, so look for it first."]
    if settings.key_file is not None:
        texts.append("After an interrupted rotate-key, the new key file may be the right one.")
    texts.append(
        'If it is lost for good, "bill-collector reset-credentials" keeps the bills and asks '
        "you to sign in to the providers again."
    )
    return " ".join(texts)


def _open_vault(settings: Settings, repo: Repo) -> Vault:
    try:
        return Vault(repo, load_or_create_key(settings, repo), now)
    except VaultError as error:
        raise Problem(f"Problem with the key: {error}.\n{_advice(settings, repo, error)}") from None


# serve


def _is_local(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _warn_if_exposed(settings: Settings) -> None:
    url = urlsplit(settings.public_url)
    listens_locally = _is_local(settings.host) or settings.published_locally
    # Whoever allows the name of this computer in the network means to use it from there.
    names = (url.hostname or "", *settings.allowed_hosts)
    if url.scheme == "https" or (listens_locally and all(map(_is_local, names))):
        return
    _complain(
        "WARNING: other devices may reach this address, and the connection is not encrypted, so "
        "they could read your password. Listen on 127.0.0.1 only, or use an HTTPS reverse proxy "
        "and set BILL_COLLECTOR_PUBLIC_URL to its address."
    )


def _greet(settings: Settings, token: str | None) -> None:
    _say(f"Bill Collector is running. Its data is in {settings.data_dir}")
    if token is None:
        _say(f"Open {settings.public_url}")
        return
    # Never through the logger: this is the one secret that has to be shown.
    _say(f"Open {settings.public_url}/setup and enter this setup token:\n\n    {token}\n")


def _serve(args: argparse.Namespace) -> None:
    settings = Settings()
    _warn_if_exposed(settings)
    with StopSignals() as signals, _database(settings, create=True) as repo:
        vault = _open_vault(settings, repo)
        registry = Registry(
            enable_simulated=settings.enable_simulated, providers=settings.providers
        )
        runner = Runner(repo, vault, registry, now, Attempts(now))
        runner.recover()
        window = (settings.window_start, settings.window_end)
        scheduler = Scheduler(runner, repo, registry, now, window=window)
        token = new_setup_token(repo)
        services = Services(repo, vault, registry, runner, scheduler, now, token)
        config = server_config(create_app(settings, services), settings)
        try:
            asyncio.run(
                serve_together(
                    config,
                    scheduler,
                    signals,
                    on_ready=lambda: _greet(settings, token),
                    on_stop=lambda: _say("Stopping. This can take about 20 seconds."),
                )
            )
        except CannotListenError:
            raise Problem(
                f"Cannot listen on {settings.host}, port {settings.port}. Another program may be "
                "using the port; BILL_COLLECTOR_PORT chooses another one."
            ) from None
    _say("Stopped.")


# Keys


def _new_key_path(settings: Settings, path: Path) -> Path:
    if settings.in_data_dir(path):
        raise Problem(
            "The key file must be outside the data folder, or a copy of the data would carry "
            f"the key that opens it. {_UNCHANGED}"
        )
    return path.absolute()


def _require_lasting(settings: Settings, path: Path) -> None:
    """Refuse a place where the only copy of a key would disappear by itself."""
    in_container = _in_container(settings)
    if is_short_lived(path, in_container=in_container):
        steps = f" {_CONTAINER_STEPS}" if in_container else ""
        raise Problem(
            "The key would be lost: that folder is only in memory or part of a container, and "
            f"disappears with it. Choose a folder on a disk.{steps} {_UNCHANGED}"
        )


def _create_key(args: argparse.Namespace) -> None:
    settings = Settings()
    path = _new_key_path(settings, args.out)
    _require_lasting(settings, path)
    write_key_file(path, generate_key())
    _say(
        f"The new key is in {path}\n"
        f"Set BILL_COLLECTOR_KEY_FILE to that path; with Docker, see compose.yaml.\n"
        "Keep a copy in a safe place, apart from your backups: without the key, the saved "
        "passwords cannot be read."
    )


def _where_to_set(path: Path) -> str:
    if is_mounted_secret(path):
        return "name the new key file under secrets in compose.yaml"
    return f"set BILL_COLLECTOR_KEY_FILE to {path}"


def _key_for_rotation(args: argparse.Namespace, settings: Settings) -> tuple[Path, bytes | None]:
    """The file for the new key, and the key if the file was made before."""
    path = _new_key_path(settings, args.new_key_file)
    _require_lasting(settings, path)
    if args.use_existing:
        return path, read_key_file(path, "--new-key-file")
    if not is_free(path):
        raise Problem(
            "The new key file exists already, and a key file is never overwritten. Choose another "
            "name. If you made it with create-key, or a rotate-key was cut short, add "
            f"--use-existing. {_UNCHANGED}"
        )
    return path, None


def _uses(repo: Repo, key: bytes) -> bool:
    """Whether the database is encrypted with this key."""
    if repo.get_meta(VAULT_MARKER) is None:
        return False
    with suppress(VaultError):
        Vault(repo, key, now)
        return True
    return False


def _is_set_up(settings: Settings, repo: Repo, key: bytes) -> bool:
    """Whether the settings already lead to this key."""
    with suppress(VaultError):
        return load_or_create_key(settings, repo) == key
    return False


def _rotate_to_file(args: argparse.Namespace, settings: Settings, repo: Repo) -> None:
    path, key = _key_for_rotation(args, settings)
    done = f"The database now uses the key in {path}\nBefore the next start, {_where_to_set(path)}."
    if key is not None and _uses(repo, key):
        if _is_set_up(settings, repo, key):
            raise Problem(
                "That file holds the key that is in use already. Make a new one with "
                f"create-key. {_UNCHANGED}"
            )
        # An earlier rotation was cut short when only the setting was left to change.
        _say(done)
        return
    vault = _open_vault(settings, repo)
    if settings.key_file is None:
        old = "the system keychain"
        # It may be there only as a leftover copy; see load_or_create_key.
        kept = "This does not delete the old key, but the start of a newer database may"
    else:
        old = str(settings.key_file)
        kept = f"The old key stays in {old}"
    _confirm(
        args,
        f"All saved sign-in data will be encrypted with a new key, kept in {path}\n"
        f"{kept}. Older backups can only be used with the old key.",
    )
    if key is None:
        key = generate_key()
        # Safely on disk before anything depends on it.
        write_key_file(path, key)
    try:
        vault.rotate(key)
    except Exception:
        if not _uses(repo, key):
            _complain(f"The rotation failed. The database still uses {old}; keep that key.")
            raise
        # The change was made, whatever failed after it.
    _say(f"{done}\nKeep the old key for as long as you keep older backups.")


def _rotate_in_keychain(args: argparse.Namespace, settings: Settings, repo: Repo) -> None:
    _open_vault(settings, repo)
    _confirm(
        args,
        "All saved sign-in data will be encrypted with a new key in the system keychain, which "
        "replaces the old one.\n"
        "- If you copied the data folder and use the copy with this keychain too, the copy will "
        "be locked out: both use the same keychain entry. This is also true for a database that "
        "you moved aside to restore a backup.\n"
        "- Older backups need the old key, which will be deleted. Their bills stay readable, "
        "but their saved passwords do not.",
    )
    remaining = rotate_keychain_key(settings, repo, now)
    _say("The database and the system keychain now use the new key.")
    if not remaining:
        _say("The old key was removed from the system keychain.")
        return
    _complain(
        "But an old key could not be removed, or this could not be checked. It may still be in "
        "the system keychain, under:\n"
        + "".join(f"    {name}\n" for name in remaining)
        + "The next start tries again. You can also delete exactly that entry yourself; on "
        "Windows it is in Credential Manager, under Windows Credentials."
    )


def _require_mounted_key(args: argparse.Namespace, old: Path) -> None:
    """In a container the new key has to come from outside, or it is lost with the container."""
    new = args.new_key_file
    is_another = new is not None and is_mounted_secret(new) and new.resolve() != old.resolve()
    if args.use_existing and is_another:
        return
    raise Problem(
        "In a container this command creates no key, because the key would be lost with the "
        "container. Make the new key file first, mount it as another file beside the old one and "
        f'add --use-existing: see "New encryption key" in compose.yaml. {_UNCHANGED}'
    )


def _rotate_key(args: argparse.Namespace) -> None:
    settings = Settings()
    if settings.key_file is not None and is_mounted_secret(settings.key_file):
        _require_mounted_key(args, settings.key_file)
    if args.new_key_file is None and (settings.key_file is not None or args.use_existing):
        raise Problem(f"Add --new-key-file with a path for the new key. {_UNCHANGED}")
    with _database(settings) as repo:
        if args.new_key_file is None:
            _rotate_in_keychain(args, settings, repo)
        else:
            _rotate_to_file(args, settings, repo)


def _key_after_reset(settings: Settings) -> tuple[bytes | None, str]:
    """The key that stays in use, if there is a usable key file, and what will happen."""
    path = settings.key_file
    if path is None:
        return None, "A new key will be made in the system keychain."
    if os.path.lexists(path):
        setting = "BILL_COLLECTOR_KEY_FILE to it"
        if is_mounted_secret(path):
            setting = "the file name at the end of compose.yaml to it"
        return read_key_file(path), (
            f"The key file stays in use: {path}\n"
            "That is right if you have just made it. It does not help if somebody else may have "
            "seen the key: then stop here, make another one with create-key, set "
            f"{setting}, and run this again. Change your passwords at the "
            "providers as well."
        )
    with suppress(VaultError):
        decode_key(str(path))
        raise Problem(
            f"BILL_COLLECTOR_KEY_FILE must be the path of a file, not a key. {_UNCHANGED}"
        )
    if is_mounted_secret(path):
        raise Problem(f"There is no key file. {_CONTAINER_STEPS} {_UNCHANGED}")
    _require_lasting(settings, path)
    return None, f"There is no key file, so a new key will be made in {path}"


def _agree_and_prepare(args: argparse.Namespace, settings: Settings) -> bytes | None:
    """Everything that comes before deleting; the key, unless it is still to be made.

    The old key may not be lost at all, so first make sure that a new one can be kept.
    """
    key, change = _key_after_reset(settings)
    _confirm(
        args,
        f"This is about the data in {settings.data_dir.resolve()}\n"
        "This deletes all saved passwords and sessions for good. "
        "You have to sign in to every provider account again.\n"
        f"{change}\n"
        "Kept: households, accounts, addresses, bills, your paid marks, the history of checks "
        "and your own password for this application.\n"
        "If the old key may still turn up, stop here: with it, nothing needs to be deleted.",
        "reset credentials",
    )
    if settings.key_file is None:
        check_keychain()
    elif key is None:
        key = generate_key()
        write_key_file(settings.key_file, key)
    return key


def _reset_credentials(args: argparse.Namespace) -> None:
    settings = Settings()
    with _database(settings) as repo:
        try:
            key = _agree_and_prepare(args, settings)
        except VaultError as error:
            raise Problem(f"Problem with the key: {error}.\n{_UNCHANGED}") from None
        repo.reset_secrets()
        Vault(repo, load_or_create_key(settings, repo) if key is None else key, now)
    where = "the system keychain" if settings.key_file is None else settings.key_file
    _say(f"Done. The key is now in {where}\nStart the application and sign in to each account.")


# Administrator and backup


def _reset_admin(args: argparse.Namespace) -> None:
    settings = Settings()
    with _database(settings) as repo:
        _confirm(
            args,
            "This removes your password for this application and signs out every browser. "
            "Everything else is kept.",
        )
        repo.delete_admin()
    _say(
        'Done. The next "bill-collector serve" prints a new setup token, with which you choose '
        "a new password."
    )


def _backup(args: argparse.Namespace) -> None:
    settings = Settings()
    _require_database(settings, create=False)
    # The real folder: behind the letter of a mapped drive SQLite cannot write.
    source, target = database_path(settings.data_dir), args.out.parent.resolve() / args.out.name
    if target.name.startswith(source.name) and settings.in_data_dir(target):
        raise Problem("That name belongs to the database itself. Choose another one.")
    try:
        back_up(source, target)
    except FileExistsError:
        raise Problem("That file exists already. Choose another name.") from None
    except BackupError as error:
        raise Problem(f"There is no backup: {error}.") from error
    except OSError as error:
        raise Problem(
            f"There is no backup ({type(error).__name__}). The folder for it must exist and be "
            "writable, with enough space."
        ) from error
    _say(
        f"The backup is in {target}\n"
        "It holds your bills and addresses, so keep it private. The key for the saved passwords "
        "is not in it. Keep a copy of a key file somewhere else; a key in the system keychain "
        "stays on this computer."
    )
    for path in partial_files(target):
        _say(
            f"Note: {path} was left by an interrupted backup and holds bill data. Unless another "
            "backup is running at the moment, delete it."
        )


# Restore


def _changed(path: Path) -> str:
    """When a database was last written, its log included."""
    parts = (path, path.with_name(f"{path.name}-wal"))
    newest = max(part.stat().st_mtime for part in parts if part.is_file())
    return f"{datetime.fromtimestamp(newest, UTC):%Y-%m-%d %H:%M} UTC"


def _what_is_replaced(settings: Settings, source: Path, lost: VaultError | None) -> str:
    """What the owner is asked to agree to; ``lost`` is why the passwords are left out."""
    database = database_path(settings.data_dir)
    start = f"The copy to restore is {source}, last changed {_changed(source.resolve())}."
    after = "Every browser is signed out, and the password for the page is the one from the copy."
    if lost is not None:
        after = (
            "Your bills come back. The passwords and sessions of the providers are not "
            "restored: you have to enter them again for every account.\n"
            f"The key in use does not open them ({lost}). If the right key may still turn up, "
            f"stop here: with it, nothing needs to be given up.\n{after}"
        )
    if not database.is_file():
        return f"{start}\nThere is no database in {settings.data_dir} yet.\n{after}"
    return (
        f"{start}\nIt replaces the database in {settings.data_dir}, last changed "
        f"{_changed(database)}, which is kept beside it under a new name.\n{after}"
    )


def _other_key(settings: Settings) -> str:
    """What the owner can do about a copy that the key in use does not open."""
    if settings.key_file is None:
        way = (
            "A key in the system keychain is deleted when it is replaced, and cannot be moved "
            "to another computer, so look for a newer backup."
        )
    else:
        way = (
            "Use the key that was in use when that file was made: set BILL_COLLECTOR_KEY_FILE "
            "to it (with Docker, name it at the end of compose.yaml) and try again."
        )
    return (
        f"{way} If that key is gone for good, add --without-passwords: the bills come back, and "
        "you enter the provider passwords again. "
        'See "A backup whose key is gone" in docs/backup.md.'
    )


@contextmanager
def _repo_of(database: Path) -> Iterator[Repo]:
    """A copy of a database as it is, not upgraded."""
    engine = sqlite_engine(URL.create("sqlite", database=str(database)))
    try:
        yield Repo(engine)
    finally:
        engine.dispose()


def _key_problem(settings: Settings, source: Path, copy: Path) -> VaultError | None:
    """Why the key in use does not open the copy, if it does not."""
    with _repo_of(copy) as repo:
        try:
            check_key(settings, repo)
        except KeychainError as error:
            raise Problem(
                f"Problem with the key: {error}, so {source} was not restored. {_UNCHANGED}\n"
                "Try again when the system keychain can be used."
            ) from None
        except VaultError as error:
            return error
    return None


def _id_in_use(database: Path) -> bytes | None:
    """Under which name the keychain has the key of the database that is replaced."""
    if not database.is_file():
        return None
    with copy_to_read(database) as copy, _repo_of(copy) as repo:
        try:
            return repo.get_meta(DATABASE_ID)
        except DatabaseError:
            # Damaged, so the restored one gets a name of its own.
            return None


def _give_up_passwords(settings: Settings, copy: Path) -> None:
    """Delete the saved passwords of the copy, so that any key will do for it.

    The key itself is left alone. In the keychain it is found under the name of the database
    that is replaced, so the copy takes that name over, and the start uses the same key.
    """
    database = database_path(settings.data_dir)
    in_use = _id_in_use(database) if settings.key_file is None else None
    with _repo_of(copy) as repo:
        repo.reset_secrets()
        if in_use is not None:
            repo.set_meta(DATABASE_ID, in_use)


def _require_known(source: Path, copy: Path) -> None:
    try:
        require_known_revision(copy)
    except NewerDatabaseError:
        raise Problem(
            f"{source} was made by a newer version of bill-collector. Install that version, or "
            f"a later one, and restore again. {_UNCHANGED}"
        ) from None


def _judge_restore(args: argparse.Namespace, settings: Settings, copy: Path) -> None:
    """Everything that can refuse, before anything is changed."""
    try:
        _require_known(args.file, copy)
        lost = _key_problem(settings, args.file, copy)
        if lost is None and args.without_passwords:
            raise Problem(
                f"Nothing calls for giving up passwords: the key in use opens {args.file}, or "
                f"it holds none. Restore it without --without-passwords. {_UNCHANGED}"
            )
        if lost is not None and not args.without_passwords:
            raise Problem(
                f"Problem with the key: {lost}, so {args.file} was not restored. {_UNCHANGED}\n"
                f"{_other_key(settings)}"
            )
        _confirm(args, _what_is_replaced(settings, args.file, lost))
        if lost is not None:
            _give_up_passwords(settings, copy)
    except (OSError, sqlite3.Error, DatabaseError) as error:
        raise Problem(
            f"{args.file} could not be checked ({type(error).__name__}), so it was not "
            "restored. Check that there is free space in the data folder, and try again. "
            f"{_UNCHANGED}"
        ) from error


def _say_restored(kept: Path | None, *, without_passwords: bool) -> None:
    _say("Restored.")
    if kept is not None and kept.is_dir():
        _say(f"The database from before was damaged. Its files are kept in {kept}")
    elif kept is not None:
        _say(
            f"The database from before is in {kept}\n"
            "It holds bill data. To go back to it, restore that file, with the key that is in "
            "use now; delete it when you no longer need it."
        )
    _say(
        "Now start the application. Every browser has to sign in again, with the password from "
        "the backup: a newer one no longer works. Change it under Settings."
    )
    if without_passwords:
        _say("Sign in to each provider account again.")


def _unfinished(database: Path, error: UnfinishedError) -> str:
    """What happened to a restore that failed late, and what to do."""
    cause = type(error.__cause__).__name__
    if error.restored:
        state = "The backup is in place, but that it is safely on disk could not be confirmed."
    else:
        state = f"The database in {database.parent} was not replaced."
    if error.left is not None:
        state += f"\nA copy of the database from before is in {error.left}"
    return (
        f"The restore did not finish ({cause}). {state}\n"
        "Check that there is free space and that the folder can be written, then run the same "
        "command again."
    )


def _restore(args: argparse.Namespace) -> None:
    settings = Settings()
    with _locked(settings):
        database = database_path(settings.data_dir)
        try:
            kept = restore(args.file, database, judge=partial(_judge_restore, args, settings))
        except RefusedError as error:
            text = f"{args.file} was not restored: {error}. {_UNCHANGED}"
            raise Problem(text) from error.__cause__
        except UnfinishedError as error:
            raise Problem(_unfinished(database, error)) from error.__cause__
        except KeyboardInterrupt:
            _complain(
                "Run the same command again: what was there before is still in place, or kept "
                "in the data folder."
            )
            raise
    _say_restored(kept, without_passwords=args.without_passwords)


# The command line


def _setting_hints(error: ValidationError | SettingsError) -> str:
    """How to write the settings that are wrong, where that is not obvious."""
    if isinstance(error, ValidationError):
        wrong = {str(found["loc"][0]) for found in error.errors() if found["loc"]}
    else:
        # It only names the setting in its text.
        wrong = {name for name in _WRITTEN_AS if f'"{name}"' in str(error)}
    return "".join(
        f" BILL_COLLECTOR_{name.upper()} is written {how}"
        for name, how in _WRITTEN_AS.items()
        if name in wrong
    )


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Explain without the message, which repeats what was typed: maybe a password."""
        self.print_usage(sys.stderr)
        self.exit(
            2,
            f'Something is missing or unknown here; see "{self.prog} --help". '
            "Passwords and keys are never given on the command line.\n",
        )


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="bill-collector",
        description="Collects household bills and shows what has to be paid.",
        epilog="Settings are read from BILL_COLLECTOR_* environment variables.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=version("bill-collector"))
    commands = parser.add_subparsers(title="commands", metavar="COMMAND", required=True)

    def command(
        name: str,
        run: Callable[[argparse.Namespace], None],
        summary: str,
        description: str | None = None,
    ) -> argparse.ArgumentParser:
        added = commands.add_parser(
            name,
            help=summary,
            description=description or summary,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            allow_abbrev=False,
        )
        added.set_defaults(run=run, name=name)
        return added

    def asks(added: argparse.ArgumentParser) -> argparse.ArgumentParser:
        added.add_argument("--yes", action="store_true", help="do not ask for a confirmation")
        return added

    command("serve", _serve, "run the application until it is stopped")
    create = command("create-key", _create_key, "write a new encryption key to a new file")
    create.add_argument("--out", type=Path, required=True, metavar="PATH", help="the new file")
    rotate = asks(command("rotate-key", _rotate_key, "replace the encryption key", _ROTATE_HELP))
    rotate.add_argument("--new-key-file", type=Path, metavar="PATH", help="file for the new key")
    rotate.add_argument(
        "--use-existing",
        action="store_true",
        help="the new key file was made before, by create-key or by a rotation cut short",
    )
    asks(command("reset-admin", _reset_admin, "forget the administrator's password"))
    asks(
        command(
            "reset-credentials",
            _reset_credentials,
            "start over with a new key after losing the old one",
            _RESET_HELP,
        )
    )
    backup = command(
        "backup", _backup, "copy the database, also while the application runs", _BACKUP_HELP
    )
    backup.add_argument("--out", type=Path, required=True, metavar="PATH", help="the new file")
    restored = asks(
        command("restore", _restore, "put a backup in the place of the database", _RESTORE_HELP)
    )
    restored.add_argument("file", type=Path, metavar="FILE", help="the backup")
    restored.add_argument(
        "--without-passwords",
        action="store_true",
        help="leave out the provider passwords of a backup whose key is gone",
    )
    return parser


def _never_fail_to_print() -> None:
    """A path with a letter the console does not know must not end a command half way."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def _run(args: argparse.Namespace) -> int:
    try:
        args.run(args)
    except KeyboardInterrupt:
        _complain("Interrupted.")
        return 130
    except (ValidationError, SettingsError) as error:
        _complain(
            f"{error}\nSettings are read from BILL_COLLECTOR_* environment variables."
            f"{_setting_hints(error)}"
        )
        return 2
    except VaultError as error:
        _complain(f"Problem with the key: {error}.")
        return 2
    except Problem as error:
        if error.__cause__ is not None:
            _log.error("the command could not go on", exc_info=error.__cause__)
        _complain(str(error))
        return 2
    except StoppedUnexpectedlyError:
        _complain("bill-collector stopped because of an error. The log above says where.")
        return 1
    except Exception as error:
        # The formatter writes the type and our own frames, never the message.
        _log.error("the command failed", exc_info=error)
        _complain("Something unexpected went wrong. The line above says where, without details.")
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    _never_fail_to_print()
    args = _parser().parse_args(argv)
    configure_logging(logging.INFO if args.name == "serve" else logging.WARNING)
    return _run(args)
