"""Encryption of provider passwords, cookies and tokens, and where its key is kept.

Errors raised here are deliberately not chained to their cause: some causes, such as a JSON
or Unicode decoding error, carry the text they failed on.
"""

import base64
import json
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
from bill_collector.storage.repo import Repo, SecretKind

_KEY_BYTES = 32
_KEY_TEXT = re.compile(r"([A-Za-z0-9_-]{43}=)(?:\r?\n)?")
_KEY_FILE_LIMIT = 64

_VERSION = b"\x01"
_NONCE_BYTES = 12

_MARKER = "vault-marker"
_MARKER_VALUE = b"bill-collector"
# Records are bound to "account:kind", so without a colon no record can match this.
_MARKER_BINDING = b"vault-marker"

# Docker mounts secrets here, often readable by everyone inside the container.
_SECRET_MOUNT = Path("/run/secrets")

_USERNAME = "master-key"
_CURRENT = "bill-collector"
# A service of its own: with two usernames in one service, the Windows backend moves
# entries around and would leave a copy of the old key behind after a rotation.
_PENDING = "bill-collector-pending"


class VaultError(Exception):
    """A key or a secret is missing, damaged or does not match; never says what it is."""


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
            return key
    raise VaultError("malformed key: expected 32 bytes as URL-safe base64")


def read_key_file(path: Path) -> bytes:
    """Read a key file, refusing one that other users can access.

    Files under ``/run/secrets`` are exempt, since Docker decides their mode.
    """
    content = None
    with suppress(OSError):
        path = path.resolve()
        if path.is_file():
            with path.open("rb") as file:
                mode = os.fstat(file.fileno()).st_mode
                content = file.read(_KEY_FILE_LIMIT)
    if content is None:
        raise VaultError(f"key file {path} is missing or cannot be read")
    exposed = sys.platform != "win32" and stat.S_IMODE(mode) & 0o077
    if exposed and not path.is_relative_to(_SECRET_MOUNT):
        raise VaultError(f"key file {path} is open to other users; run: chmod 600 {path}")
    # Latin-1 accepts any byte, so decode_key gives the only error there is.
    return decode_key(content.decode("latin-1"))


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


def _opens(cipher: AESGCM, marker: bytes | None) -> bool:
    return marker is not None and _unseal(cipher, marker, _MARKER_BINDING) == _MARKER_VALUE


def _binding(account_id: str, kind: SecretKind) -> bytes:
    return f"{account_id}:{kind}".encode()


def _to_json(value: dict[str, Any]) -> bytes:
    if isinstance(value, dict):
        with suppress(TypeError, ValueError, RecursionError):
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

        A database without secrets adopts the key. ``clock`` returns the time in UTC.
        """
        self._repo = repo
        self._cipher = _cipher(key)
        self._clock = clock
        if repo.get_meta(_MARKER) is None:
            if repo.list_secrets():
                raise VaultError("the database has secrets but nothing to check the key against")
            repo.set_meta(_MARKER, _seal_marker(self._cipher))
        if not _opens(self._cipher, repo.get_meta(_MARKER)):
            raise VaultError("the key does not match the database")

    def store(self, account_id: str, kind: SecretKind, value: dict[str, Any]) -> None:
        """Encrypt and store a JSON object, replacing the previous one."""
        sealed = _seal(self._cipher, _to_json(value), _binding(account_id, kind))
        self._repo.put_secret(account_id, kind, sealed, self._clock())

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
        self._repo.replace_secrets(records, {_MARKER: _seal_marker(cipher)})
        self._cipher = cipher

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
    raise VaultError(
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


def _promote(key: bytes) -> None:
    """Make the pending key the current one."""
    _write_entry(_CURRENT, key)
    # A leftover is harmless: it is only looked at when the current key does not fit.
    with suppress(VaultError):
        _in_keychain(lambda backend: backend.delete_password(_PENDING, _USERNAME))


def _matching_key(service: str, marker: bytes) -> bytes | None:
    """The key in the entry, if it is the one the database uses."""
    text = _read_entry(service)
    if text is not None:
        with suppress(VaultError):
            key = decode_key(text)
            if _opens(_cipher(key), marker):
                return key
    return None


def _first_key(repo: Repo) -> bytes:
    """The key for a database that has no marker yet."""
    text = _read_entry(_CURRENT)
    if text is not None:
        return decode_key(text)
    if repo.list_secrets():
        raise VaultError("the database has secrets but the system keychain has no key")
    key = generate_key()
    _write_entry(_CURRENT, key)
    return key


def load_or_create_key(settings: Settings, repo: Repo) -> bytes:
    """The master key, from the key file if one is set and the system keychain otherwise.

    A key is only ever created in the keychain, for a database that never had one. If a
    keychain rotation was cut short, this finds which key the database uses and settles on it.
    """
    if settings.key_file is not None:
        return read_key_file(settings.key_file)
    marker = repo.get_meta(_MARKER)
    if marker is None:
        return _first_key(repo)
    key = _matching_key(_CURRENT, marker)
    if key is None:
        key = _matching_key(_PENDING, marker)
        if key is None:
            raise VaultError("the system keychain has no key that matches the database")
        _promote(key)
    return key


def rotate_keychain_key(settings: Settings, repo: Repo, clock: Callable[[], datetime]) -> None:
    """Replace the master key in the system keychain and re-encrypt everything with it.

    The application must be stopped, as for :meth:`Vault.rotate`. The new key is kept as
    pending until the database uses it, so after a crash at any point
    :func:`load_or_create_key` still finds the right one.
    """
    if settings.key_file is not None:
        raise VaultError("the key is in a key file, not in the system keychain")
    # This also moves a pending key that is in use to safety before it is overwritten.
    vault = Vault(repo, load_or_create_key(settings, repo), clock)
    new_key = generate_key()
    _write_entry(_PENDING, new_key)
    vault.rotate(new_key)
    _promote(new_key)
