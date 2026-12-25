"""Encryption of provider passwords, cookies and tokens, and where its key is kept.

Errors raised here are deliberately not chained to their cause: some causes, such as a JSON
or Unicode decoding error, carry the text they failed on.
"""

import base64
import json
import logging
import os
import re
import secrets
import stat
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import keyring
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from keyring.backend import KeyringBackend
from keyring.backends.chainer import ChainerBackend

from bill_collector.config import Settings
from bill_collector.files import give_name
from bill_collector.storage.repo import DATABASE_ID, VAULT_MARKER, Repo, SecretKind

_log = logging.getLogger(__name__)

_KEY_BYTES = 32
_KEY_TEXT = re.compile(r"([A-Za-z0-9_-]{43}=)(?:\r?\n)?")
_KEY_FILE_LIMIT = 64

_VERSION = b"\x01"
_NONCE_BYTES = 12

_MARKER_VALUE = b"bill-collector"
# Records are bound to "account:kind", so without a colon no record can match this.
_MARKER_BINDING = b"vault-marker"

# Docker mounts secrets here, often readable by everyone inside the container.
_SECRET_MOUNT = Path("/run/secrets")

# Keychain services end in ":" and the database ID, so databases do not share a key.
#
# Before the Windows backend of keyring replaces an entry, it copies what is there to an entry
# named "master-key@<service>", also for the same username. After a rotation that is the old key,
# so _forget_old_keys deletes it. The backend also reads the copy if the entry itself is missing.
_USERNAME = "master-key"
_CURRENT = "bill-collector"
_PENDING = "bill-collector-pending"
_TRIAL = "bill-collector-trial"

_FOLDER = (
    "Docker creates one if it starts before the key file exists. Remove that empty folder first, "
    "on the computer itself if this runs in a container"
)


class VaultError(Exception):
    """A key or a secret is missing, damaged or does not match; never says what it is."""


class KeychainError(VaultError):
    """The system keychain cannot be used at the moment, so whether it has a key is unknown."""


# Keys as text


def generate_key() -> bytes:
    """A new random master key."""
    return secrets.token_bytes(_KEY_BYTES)


def encode_key(key: bytes) -> str:
    """The key as written to a key file: URL-safe base64, without a newline."""
    return base64.urlsafe_b64encode(key).decode("ascii")


def decode_key(text: str) -> bytes:
    """Read what :func:`encode_key` wrote, with at most one trailing newline."""
    match = _KEY_TEXT.fullmatch(text)
    if match:
        key = base64.urlsafe_b64decode(match[1])
        # Differs when the unused last bits are set, which means the text was altered.
        if encode_key(key) == match[1]:
            if not any(key):
                raise VaultError("the key is all zeros, which anyone could guess")
            return key
    raise VaultError("malformed key: expected 32 bytes as URL-safe base64")


def current_user() -> str:
    """How to call the user this process runs as; in a container only the number is known."""
    if sys.platform == "win32":
        return "this user"
    return f"this user (UID {os.geteuid()})"


def is_mounted_secret(path: Path) -> bool:
    """Whether the path leads to where Docker mounts secrets."""
    return path.resolve().is_relative_to(_SECRET_MOUNT)


def _denied(path: Path, setting: str) -> str:
    text = f"the key file set by {setting} cannot be read by {current_user()}"
    if path.is_relative_to(_SECRET_MOUNT):
        text += "; the comments in compose.yaml say how to let the container read it"
    return text


def read_key_file(path: Path, setting: str = "BILL_COLLECTOR_KEY_FILE") -> bytes:
    """Read a key file, refusing one that other users can access.

    Files under ``/run/secrets`` are exempt, since Docker decides their mode. ``setting`` is
    where the path came from. It is named instead of a path that leads nowhere, because that
    may be a key pasted by mistake.
    """
    content = None
    denied = is_folder = False
    try:
        path = path.resolve()
        is_folder = path.is_dir()
        if path.is_file():
            with path.open("rb") as file:
                mode = os.fstat(file.fileno()).st_mode
                content = file.read(_KEY_FILE_LIMIT)
    except PermissionError:
        denied = True
    except OSError:
        pass
    if denied:
        raise VaultError(_denied(path, setting))
    if is_folder:
        raise VaultError(
            f"there is a folder where the key file set by {setting} should be; {_FOLDER}"
        )
    if content is None:
        raise VaultError(f"the key file set by {setting} is missing or cannot be read")
    exposed = sys.platform != "win32" and stat.S_IMODE(mode) & 0o077
    if exposed and not path.is_relative_to(_SECRET_MOUNT):
        raise VaultError(f"key file {path} is open to other users; run: chmod 600 {path}")
    if not content:
        raise VaultError(
            f"the key file set by {setting} is empty, probably left by an interrupted command; "
            "delete it and use the right file or a new one"
        )
    # Latin-1 accepts any byte, so decode_key gives the only error there is.
    return decode_key(content.decode("latin-1"))


def _sync_folder(folder: Path) -> None:
    """See new names in a folder safely on disk, where the system has a way to ask for it."""
    if sys.platform != "win32":
        with suppress(OSError):
            descriptor = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def is_free(path: Path) -> bool:
    """Whether a new key file can get this name.

    Raises :class:`VaultError` if something is there that is no key and has to go first.
    """
    try:
        if path.is_dir():
            raise VaultError(f"there is a folder where the new key file should be; {_FOLDER}")
        if path.is_file() and path.stat().st_size == 0:
            raise VaultError(
                "the file exists already but is empty, probably left by an interrupted command; "
                "delete it and try again"
            )
        return not os.path.lexists(path)
    except OSError:
        raise VaultError(
            "cannot look for the new key file: its folder must exist, and this user must be "
            "allowed to enter it"
        ) from None


def _write_new(path: Path, content: bytes) -> None:
    """Write a file that does not exist yet, and return once it is on disk and read back."""
    kept = False
    # Exclusive: also refuses a link, and a file that appears at the last moment.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        kept = path.read_bytes() == content
    finally:
        if not kept:
            with suppress(OSError):
                path.unlink()
    if not kept:
        raise OSError("the file was not kept")


def write_key_file(path: Path, key: bytes) -> None:
    """Write a key to a new file for its owner only; an existing file is never touched.

    When this returns, the file is on disk and was read back, so data may depend on it. The
    name appears only with the whole key behind it, except on file systems without links.
    """
    content = encode_key(key).encode() + b"\n"
    taken = VaultError("the file exists already, and a key file is never overwritten")
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        if not is_free(path):
            raise taken
        try:
            _write_new(temporary, content)
            if not give_name(temporary, path):
                _write_new(path, content)
        finally:
            with suppress(OSError):
                temporary.unlink()
    except FileExistsError:
        raise taken from None
    except OSError:
        raise VaultError(
            "cannot write the key file: its folder must exist and be writable, with free space"
        ) from None
    _sync_folder(path.parent)


# Sealing


def _cipher(key: bytes) -> AESGCM:
    # AESGCM itself would also accept the shorter keys of AES-128 and AES-192.
    if len(key) != _KEY_BYTES:
        raise VaultError(f"the key must be {_KEY_BYTES} bytes")
    return AESGCM(key)


def _seal(cipher: AESGCM, plain: bytes, binding: bytes) -> bytes:
    nonce = secrets.token_bytes(_NONCE_BYTES)
    return _VERSION + nonce + cipher.encrypt(nonce, plain, binding)


def _unseal(cipher: AESGCM, sealed: bytes, binding: bytes) -> bytes | None:
    """The content, or ``None`` if the key, the binding or any byte is not the original."""
    if not sealed.startswith(_VERSION):
        return None
    body = sealed[len(_VERSION) :]
    with suppress(InvalidTag, ValueError):
        return cipher.decrypt(body[:_NONCE_BYTES], body[_NONCE_BYTES:], binding)
    return None


def _seal_marker(cipher: AESGCM) -> bytes:
    return _seal(cipher, _MARKER_VALUE, _MARKER_BINDING)


def _opens(cipher: AESGCM, marker: bytes) -> bool:
    return _unseal(cipher, marker, _MARKER_BINDING) == _MARKER_VALUE


def _binding(account_id: str, kind: SecretKind) -> bytes:
    return f"{account_id}:{kind}".encode()


def _has_text_keys(value: Any) -> bool:
    """Whether every dictionary inside has only text keys; json would convert others."""
    if isinstance(value, dict):
        return all(isinstance(key, str) and _has_text_keys(item) for key, item in value.items())
    return not isinstance(value, list | tuple) or all(map(_has_text_keys, value))


def _to_json(value: dict[str, Any]) -> bytes:
    if isinstance(value, dict):
        with suppress(TypeError, ValueError, RecursionError):
            if _has_text_keys(value):
                return json.dumps(value, allow_nan=False).encode()
    raise VaultError("a secret must be a JSON object")


def _from_json(plain: bytes) -> dict[str, Any]:
    value = None
    with suppress(ValueError):
        value = json.loads(plain)
    if not isinstance(value, dict):
        raise VaultError("a stored secret is not a JSON object")
    return value


class Vault:
    """Stores secrets encrypted, each bound to its account and kind."""

    def __init__(self, repo: Repo, key: bytes, clock: Callable[[], datetime]) -> None:
        """Open the vault; raise :class:`VaultError` if the key is not the database's.

        A database without secrets adopts the key. ``clock`` returns the time in UTC. Only one
        process may use the vault of a database at a time; the marker is still never
        overwritten if two of them start together.
        """
        self._repo = repo
        self._cipher = _cipher(key)
        self._clock = clock
        marker = repo.ensure_marker(_seal_marker(self._cipher))
        if marker is None:
            raise VaultError("the database has secrets but nothing to check the key against")
        if not _opens(self._cipher, marker):
            raise VaultError("the key does not match the database")

    def store(
        self, account_id: str, kind: SecretKind, value: dict[str, Any], at: datetime | None = None
    ) -> None:
        """Encrypt and store a JSON object, replacing the previous one.

        ``at`` is when it was obtained, if that was not just now.
        """
        self._repo.put_secret(
            account_id, kind, self._sealed(account_id, kind, value), at or self._clock()
        )

    def store_sign_in(
        self, account_id: str, credentials: dict[str, str], session: dict[str, Any]
    ) -> None:
        """Store what a sign-in gave and make the account ready for a check, all or nothing."""
        sealed: dict[SecretKind, bytes] = {
            "credentials": self._sealed(account_id, "credentials", credentials),
            "session": self._sealed(account_id, "session", session),
        }
        self._repo.save_sign_in(account_id, sealed, self._clock())

    def load(self, account_id: str, kind: SecretKind) -> dict[str, Any] | None:
        """The stored object, or ``None`` if there is none."""
        sealed = self._repo.get_secret(account_id, kind)
        return None if sealed is None else _from_json(self._open(account_id, kind, sealed))

    def rotate(self, new_key: bytes) -> None:
        """Re-encrypt everything with a new key, in one transaction.

        On any failure the old key stays in force. The application must be stopped: a secret
        stored by another process meanwhile would be lost. The caller keeps ``new_key``
        somewhere safe *before* calling this.
        """
        cipher = _cipher(new_key)
        records = []
        for record in self._repo.list_secrets():
            plain = self._open(record.account_id, record.kind, record.sealed)
            sealed = _seal(cipher, plain, _binding(record.account_id, record.kind))
            records.append(replace(record, sealed=sealed))
        self._repo.replace_secrets(records, {VAULT_MARKER: _seal_marker(cipher)})
        self._cipher = cipher

    def _sealed(self, account_id: str, kind: SecretKind, value: dict[str, Any]) -> bytes:
        return _seal(self._cipher, _to_json(value), _binding(account_id, kind))

    def _open(self, account_id: str, kind: SecretKind, sealed: bytes) -> bytes:
        plain = _unseal(self._cipher, sealed, _binding(account_id, kind))
        if plain is None:
            raise VaultError(f"the stored {kind} of account {account_id} cannot be decrypted")
        return plain


# Keychain


def _is_secure(backend: KeyringBackend) -> bool:
    """Whether keyring recommends the backend; plaintext, null and fail are below 1."""
    with suppress(Exception):
        return bool(backend.priority >= 1)
    return False


def _in_keychain[T](action: Callable[[KeyringBackend], T]) -> T:
    """Run the action on the system keychain, whatever its backend may raise."""
    with suppress(Exception):
        backend = keyring.get_keyring()
        # A chain may include a plaintext backend, so take a secure member instead.
        members = backend.backends if isinstance(backend, ChainerBackend) else [backend]
        return action(next(filter(_is_secure, members)))
    raise KeychainError(
        "cannot use the system keychain: unlock it, or if this machine has none, "
        "set BILL_COLLECTOR_KEY_FILE to the path of a key file"
    )


def _read_entry(service: str) -> str | None:
    return _in_keychain(lambda backend: backend.get_password(service, _USERNAME))


def _write_entry(service: str, key: bytes) -> None:
    text = encode_key(key)
    _in_keychain(lambda backend: backend.set_password(service, _USERNAME, text))
    # Data is about to depend on this entry, so do not take the backend's word for it.
    if _read_entry(service) != text:
        raise VaultError("the system keychain did not keep the key")


def _copy_of(service: str) -> str:
    """Where the Windows backend copies an entry to; the name also works as a service."""
    return f"{_USERNAME}@{service}"


def _forget_old_key(service: str, key: bytes) -> bool:
    """Delete the entry unless it holds ``key``; whether it certainly holds no other key now."""

    def holds_another() -> bool:
        return _read_entry(service) not in (None, encode_key(key))

    with suppress(VaultError):
        if holds_another():
            with suppress(VaultError):
                _in_keychain(lambda backend: backend.delete_password(service, _USERNAME))
        return not holds_another()
    return False


def _copies(database_id: str) -> list[str]:
    return [_copy_of(f"{name}:{database_id}") for name in (_CURRENT, _PENDING)]


def _forget_old_keys(database_id: str, key: bytes) -> list[str]:
    """Delete the copies of old keys; the names of entries where one may still be.

    Only for a ``key`` that the current entry was just seen to hold and the database to use. A
    copy of that same key is kept, because it could be the one that was read. A pending key is
    kept too: a copy of the data folder may depend on it.
    """
    return [copy for copy in _copies(database_id) if not _forget_old_key(copy, key)]


def _is_in_a_copy(database_id: str, key: bytes) -> bool:
    return encode_key(key) in map(_read_entry, _copies(database_id))


def _key_in_a_copy(database_id: str, marker: bytes) -> bytes:
    """The key of a backup from before a rotation, if Windows still has a copy of it.

    The keychain stays as it is. A newer key is in the current entry, and the database that was
    moved aside for the backup needs it; writing it back would also push out this one.
    """
    for copy in _copies(database_id):
        key = _matching_key(copy, marker)
        if key is not None:
            _log.warning(
                "this database uses an older key, which is only in a leftover copy in the "
                "system keychain; starting the newer database deletes that copy, and then the "
                "passwords saved in this one are lost; to keep them, first stop the program and "
                "move to a key file with: bill-collector rotate-key --new-key-file PATH"
            )
            return key
    raise VaultError("the system keychain has no key that matches the database")


def _promote(database_id: str, key: bytes) -> bool:
    """Make the pending key the current one; ``False`` if the keychain did not allow it."""
    with suppress(VaultError):
        _write_entry(f"{_CURRENT}:{database_id}", key)
        # A leftover is harmless: it is only looked at when the current key does not fit.
        with suppress(VaultError):
            pending = f"{_PENDING}:{database_id}"
            _in_keychain(lambda backend: backend.delete_password(pending, _USERNAME))
        return True
    return False


def check_keychain() -> None:
    """Raise :class:`VaultError` unless the system keychain keeps what is written to it.

    Tried with an entry of its own, which is deleted again.
    """
    service = f"{_TRIAL}:{secrets.token_hex(8)}"
    try:
        _write_entry(service, generate_key())
    finally:
        # A leftover is harmless: it is no key of any database.
        with suppress(VaultError):
            _in_keychain(lambda backend: backend.delete_password(service, _USERNAME))


def _database_id(repo: Repo) -> str:
    database_id = repo.ensure_database_id()
    if database_id is None:
        raise VaultError(
            "the database was not used with the system keychain before; "
            "set BILL_COLLECTOR_KEY_FILE to its key file"
        )
    return database_id


def _matching_key(service: str, marker: bytes) -> bytes | None:
    """The key in the entry, if it is the one the database uses."""
    text = _read_entry(service)
    if text is not None:
        with suppress(VaultError):
            key = decode_key(text)
            if _opens(_cipher(key), marker):
                return key
    return None


def _first_key(repo: Repo, service: str) -> bytes:
    """The key for a database that has no marker yet."""
    text = _read_entry(service)
    if text is not None:
        return decode_key(text)
    if repo.list_secrets():
        raise VaultError("the database has secrets but the system keychain has no key")
    key = generate_key()
    _write_entry(service, key)
    return key


def check_key(settings: Settings, repo: Repo) -> None:
    """Raise :class:`VaultError` unless the key in use opens the database.

    Only reads: no key is made, moved or deleted, and nothing is written to the database. A
    database without saved secrets needs no key yet.
    """
    marker = repo.get_meta(VAULT_MARKER)
    if marker is None:
        if repo.list_secrets():
            raise VaultError("the database has secrets but nothing to check the key against")
        return
    if settings.key_file is not None:
        if not _opens(_cipher(read_key_file(settings.key_file)), marker):
            raise VaultError("the key does not match the database")
        return
    database_id = repo.get_meta(DATABASE_ID)
    if database_id is None:
        raise VaultError(
            "the database was not used with the system keychain before; "
            "set BILL_COLLECTOR_KEY_FILE to its key file"
        )
    name = database_id.decode()
    # Everywhere that load_or_create_key would look.
    services = (f"{_CURRENT}:{name}", f"{_PENDING}:{name}", *_copies(name))
    if all(_matching_key(service, marker) is None for service in services):
        raise VaultError("the system keychain has no key that matches the database")


def load_or_create_key(settings: Settings, repo: Repo) -> bytes:
    """The master key, from the key file if one is set and the system keychain otherwise.

    A key is only ever created in the keychain, for a database that never had one. If a
    keychain rotation was cut short, this finds which key the database uses, settles on it and
    deletes the old one. For a restored backup it also looks at the copies of old keys.

    Two processes must not do this for one database at a time: each could create a key.
    """
    if settings.key_file is not None:
        return read_key_file(settings.key_file)
    # Stored before the key, and the key before the marker, so stopping in between is safe.
    database_id = _database_id(repo)
    current = f"{_CURRENT}:{database_id}"
    marker = repo.get_meta(VAULT_MARKER)
    if marker is None:
        return _first_key(repo, current)
    key = _matching_key(current, marker)
    if key is None:
        key = _matching_key(f"{_PENDING}:{database_id}", marker)
        # The pending entry may be missing, and Windows then answers with the copy of it.
        if key is None or _is_in_a_copy(database_id, key):
            return _key_in_a_copy(database_id, marker)
        if not _promote(database_id, key):
            _log.warning("could not finish the key rotation in the keychain; will try again")
            return key
    if _forget_old_keys(database_id, key):
        _log.warning(
            "an old key may still be in the system keychain, because its entry could not be "
            'deleted or checked; the name starts with "%s@%s"; the next start tries again',
            _USERNAME,
            _CURRENT,
        )
    return key


def rotate_keychain_key(settings: Settings, repo: Repo, clock: Callable[[], datetime]) -> list[str]:
    """Replace the master key in the system keychain and re-encrypt everything with it.

    Returns the names of keychain entries that may still hold an old key because they could not
    be deleted or checked. The rotation counts all the same.

    The application must be stopped, as for :meth:`Vault.rotate`. The new key is kept as
    pending until the database uses it, so after a crash at any point
    :func:`load_or_create_key` still finds the right one.
    """
    if settings.key_file is not None:
        raise VaultError("the key is in a key file, not in the system keychain")
    key = load_or_create_key(settings, repo)
    database_id = _database_id(repo)
    # If an earlier rotation is unfinished, pending may be the only copy of the key in use.
    if _read_entry(f"{_CURRENT}:{database_id}") != encode_key(key):
        if _is_in_a_copy(database_id, key):
            raise VaultError(
                "the system keychain also holds a newer key, which the database from before the "
                "restore needs, so nothing was changed; use a key file for this database, with "
                "rotate-key --new-key-file PATH"
            )
        raise VaultError("an earlier key rotation could not be finished in the system keychain")
    vault = Vault(repo, key, clock)
    new_key = generate_key()
    _write_entry(f"{_PENDING}:{database_id}", new_key)
    vault.rotate(new_key)
    if not _promote(database_id, new_key):
        raise VaultError(
            "the database already uses the new key, but the system keychain still lists it as "
            "pending, and the old key is still there too; the next start finishes the job"
        )
    return _forget_old_keys(database_id, new_key)
