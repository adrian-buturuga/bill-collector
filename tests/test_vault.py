import base64
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import keyring
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from keyring.backend import KeyringBackend
from keyring.backends import fail, null
from keyring.core import load_keyring
from sqlalchemy import Engine

from bill_collector.config import Settings
from bill_collector.storage.repo import Account, NotFoundError, Repo, SecretKind, open_database
from bill_collector.vault import (
    Vault,
    VaultError,
    decode_key,
    encode_key,
    generate_key,
    load_or_create_key,
    rotate_keychain_key,
)

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
KEY = bytes(range(32))
OTHER_KEY = bytes(range(100, 132))
HIDDEN = "correct-horse-battery"
VALUE = {"user": "someone", "password": HIDDEN, "cookies": [{"n": "ș", "v": None}]}

MAIN = ("bill-collector", "master-key")
PENDING = ("bill-collector-pending", "master-key")

type Keychain = dict[tuple[str, str], str]


def clock() -> datetime:
    return NOW


def later() -> datetime:
    return LATER


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def engine(data_dir: Path) -> Iterator[Engine]:
    engine = open_database(data_dir)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine: Engine) -> Repo:
    return Repo(engine)


@pytest.fixture
def settings(data_dir: Path) -> Settings:
    return Settings(data_dir=data_dir, key_file=None)


@pytest.fixture
def accounts(repo: Repo) -> list[Account]:
    home = repo.add_household("Home")
    return [repo.add_account(home.id, "simulated", name, {}) for name in ("A", "B")]


@pytest.fixture
def account_id(accounts: list[Account]) -> str:
    return accounts[0].id


def assert_reveals_nothing(error: BaseException, *hidden: str) -> None:
    """Neither the error nor anything chained to it carries a secret."""
    assert error.__cause__ is None
    assert error.__context__ is None
    shown = f"{error!r} {error} {error.args}"
    for text in (*hidden, HIDDEN, encode_key(KEY), encode_key(OTHER_KEY), repr(KEY)):
        assert text not in shown


# Sealing


def test_round_trip(repo: Repo, account_id: str) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(account_id, "credentials", VALUE)
    assert vault.load(account_id, "credentials") == VALUE
    assert vault.load(account_id, "session") is None
    assert repo.secret_updated_at(account_id, "credentials") == NOW


def test_storing_again_replaces_the_value(repo: Repo, account_id: str) -> None:
    Vault(repo, KEY, clock).store(account_id, "session", {"token": "old"})
    vault = Vault(repo, KEY, later)
    vault.store(account_id, "session", {})
    assert vault.load(account_id, "session") == {}
    assert repo.secret_updated_at(account_id, "session") == LATER


def test_record_format(repo: Repo, account_id: str) -> None:
    Vault(repo, KEY, clock).store(account_id, "session", {"a": 1})
    sealed = repo.get_secret(account_id, "session")
    assert sealed is not None and sealed[0] == 1
    plain = AESGCM(KEY).decrypt(sealed[1:13], sealed[13:], f"{account_id}:session".encode())
    assert plain in (b'{"a": 1}', b'{"a":1}')


def test_same_value_is_sealed_differently_each_time(repo: Repo, account_id: str) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(account_id, "credentials", VALUE)
    first = repo.get_secret(account_id, "credentials")
    vault.store(account_id, "credentials", VALUE)
    second = repo.get_secret(account_id, "credentials")
    assert first and second and first[1:13] != second[1:13] and first[13:] != second[13:]


def test_database_files_hold_no_plaintext_or_key(
    repo: Repo, data_dir: Path, account_id: str
) -> None:
    Vault(repo, KEY, clock).store(account_id, "credentials", VALUE)
    content = b"".join(path.read_bytes() for path in data_dir.iterdir())
    assert account_id.encode() in content  # the files searched do hold the record
    for hidden in (HIDDEN.encode(), b"someone", KEY, encode_key(KEY).encode()):
        assert hidden not in content


@pytest.mark.parametrize(("target", "kind"), [(0, "session"), (1, "credentials")])
def test_moved_record_is_refused(
    repo: Repo, accounts: list[Account], target: int, kind: SecretKind
) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(accounts[0].id, "credentials", VALUE)
    sealed = repo.get_secret(accounts[0].id, "credentials")
    assert sealed is not None
    repo.put_secret(accounts[target].id, kind, sealed, NOW)
    with pytest.raises(VaultError) as caught:
        vault.load(accounts[target].id, kind)
    assert_reveals_nothing(caught.value)


def test_marker_cannot_pass_as_a_record(repo: Repo, account_id: str) -> None:
    vault = Vault(repo, KEY, clock)
    marker = repo.get_meta("vault-marker")
    assert marker is not None
    for kind in ("credentials", "session"):
        repo.put_secret(account_id, kind, marker, NOW)
        with pytest.raises(VaultError):
            vault.load(account_id, kind)


def test_any_changed_or_missing_byte_is_refused(repo: Repo, account_id: str) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(account_id, "session", {"t": "x"})
    sealed = repo.get_secret(account_id, "session")
    assert sealed is not None
    changed = [sealed[:i] + bytes([byte ^ 1]) + sealed[i + 1 :] for i, byte in enumerate(sealed)]
    shortened = [sealed[:length] for length in range(len(sealed))]
    for damaged in (*changed, *shortened, sealed + b"\0"):
        repo.put_secret(account_id, "session", damaged, NOW)
        with pytest.raises(VaultError):
            vault.load(account_id, "session")


@pytest.mark.parametrize(
    "value",
    [
        {"password": HIDDEN, "extra": object()},
        {"password": HIDDEN, "extra": float("nan")},
        {"password": HIDDEN, "extra": HIDDEN.encode()},
        [HIDDEN],
        HIDDEN,
    ],
)
def test_only_json_objects_are_stored(repo: Repo, account_id: str, value: Any) -> None:
    with pytest.raises(VaultError) as caught:
        Vault(repo, KEY, clock).store(account_id, "credentials", value)
    assert_reveals_nothing(caught.value)
    assert repo.get_secret(account_id, "credentials") is None


@pytest.mark.parametrize("plain", [f'["{HIDDEN}"]', f'{{"password": "{HIDDEN}', HIDDEN])
def test_sealed_content_that_is_not_an_object(repo: Repo, account_id: str, plain: str) -> None:
    vault = Vault(repo, KEY, clock)
    nonce = bytes(12)
    sealed = AESGCM(KEY).encrypt(nonce, plain.encode(), f"{account_id}:session".encode())
    repo.put_secret(account_id, "session", b"\x01" + nonce + sealed, NOW)
    with pytest.raises(VaultError) as caught:
        vault.load(account_id, "session")
    assert_reveals_nothing(caught.value)


def test_unknown_account_is_refused(repo: Repo) -> None:
    with pytest.raises(NotFoundError):
        Vault(repo, KEY, clock).store("missing", "session", VALUE)


def test_repr_shows_no_key(repo: Repo) -> None:
    vault = Vault(repo, KEY, clock)
    for hidden in (repr(KEY), encode_key(KEY), KEY.hex()):
        assert hidden not in repr(vault) + str(vault) + repr(vars(vault))


# The marker


def test_wrong_key_is_refused_on_construction(repo: Repo) -> None:
    Vault(repo, KEY, clock)
    Vault(repo, KEY, clock)
    with pytest.raises(VaultError) as caught:
        Vault(repo, OTHER_KEY, clock)
    assert_reveals_nothing(caught.value)


@pytest.mark.parametrize("size", [0, 16, 24, 31, 33])
def test_key_must_be_32_bytes(repo: Repo, size: int) -> None:
    with pytest.raises(VaultError):
        Vault(repo, bytes(size), clock)
    vault = Vault(repo, KEY, clock)
    with pytest.raises(VaultError):
        vault.rotate(bytes(size))
    Vault(repo, KEY, clock)


def test_secrets_without_a_marker_are_refused(repo: Repo, account_id: str) -> None:
    repo.put_secret(account_id, "session", b"sealed", NOW)
    with pytest.raises(VaultError):
        Vault(repo, KEY, clock)
    assert repo.get_meta("vault-marker") is None


# Rotation


def test_rotation_moves_everything_to_the_new_key(repo: Repo, accounts: list[Account]) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(accounts[0].id, "credentials", VALUE)
    vault.store(accounts[0].id, "session", {"token": "1"})
    Vault(repo, KEY, later).store(accounts[1].id, "session", {"token": "2"})

    vault.rotate(OTHER_KEY)

    for reader in (vault, Vault(repo, OTHER_KEY, clock)):
        assert reader.load(accounts[0].id, "credentials") == VALUE
        assert reader.load(accounts[0].id, "session") == {"token": "1"}
        assert reader.load(accounts[1].id, "session") == {"token": "2"}
    assert repo.secret_updated_at(accounts[0].id, "session") == NOW
    assert repo.secret_updated_at(accounts[1].id, "session") == LATER
    with pytest.raises(VaultError):
        Vault(repo, KEY, clock)


def test_failure_while_writing_leaves_the_old_key_working(
    repo: Repo, engine: Engine, accounts: list[Account]
) -> None:
    vault = Vault(repo, KEY, clock)
    for account in accounts:
        vault.store(account.id, "credentials", VALUE)
    # The marker is written last, so by then every secret has been rewritten.
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER fail BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT, 'disk'); END"
        )
    with pytest.raises(Exception, match="disk"):
        vault.rotate(OTHER_KEY)

    for reader in (vault, Vault(repo, KEY, clock)):
        assert [reader.load(a.id, "credentials") for a in accounts] == [VALUE, VALUE]
    with pytest.raises(VaultError):
        Vault(repo, OTHER_KEY, clock)


def test_unreadable_secret_stops_rotation(repo: Repo, accounts: list[Account]) -> None:
    vault = Vault(repo, KEY, clock)
    vault.store(accounts[0].id, "credentials", VALUE)
    repo.put_secret(accounts[1].id, "credentials", b"damaged", NOW)
    with pytest.raises(VaultError):
        vault.rotate(OTHER_KEY)
    assert Vault(repo, KEY, clock).load(accounts[0].id, "credentials") == VALUE


# Key text


def test_generated_keys_are_random_and_encode_as_url_safe_base64() -> None:
    first, second = generate_key(), generate_key()
    assert len(first) == len(second) == 32 and first != second
    assert base64.urlsafe_b64decode(encode_key(first)) == first
    assert decode_key(encode_key(first)) == first


@pytest.mark.parametrize("newline", ["", "\n", "\r\n"])
def test_one_trailing_newline_is_accepted(newline: str) -> None:
    assert decode_key(encode_key(KEY) + newline) == KEY


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\n",
        encode_key(KEY) + "\n\n",
        " " + encode_key(KEY),
        encode_key(KEY) + " ",
        encode_key(KEY).rstrip("="),
        encode_key(KEY) + "=",
        encode_key(KEY)[:10] + "\n" + encode_key(KEY)[10:],
        "\ufeff" + encode_key(KEY),
        base64.b64encode(b"\xff" * 32).decode(),
        base64.urlsafe_b64encode(bytes(31)).decode(),
        base64.urlsafe_b64encode(bytes(33)).decode(),
        "A" * 42 + "B=",  # the unused last bits are not zero
        KEY.hex(),
    ],
)
def test_malformed_key_text_is_refused(text: str) -> None:
    with pytest.raises(VaultError) as caught:
        decode_key(text)
    assert_reveals_nothing(caught.value)


# Key file


def with_key_file(settings: Settings, path: Path) -> Settings:
    return Settings(data_dir=settings.data_dir, key_file=path)


def write_key_file(path: Path, content: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(content)
    path.chmod(mode)
    return path


def test_key_file_is_used_instead_of_the_keychain(
    settings: Settings, repo: Repo, tmp_path: Path, keychain: Keychain
) -> None:
    keychain[MAIN] = encode_key(OTHER_KEY)
    path = write_key_file(tmp_path / "key", encode_key(KEY).encode() + b"\n")
    assert load_or_create_key(with_key_file(settings, path), repo) == KEY


def test_missing_key_file_is_never_created(
    settings: Settings, repo: Repo, tmp_path: Path, keychain: Keychain
) -> None:
    path = tmp_path / "missing"
    with pytest.raises(VaultError) as caught:
        load_or_create_key(with_key_file(settings, path), repo)
    assert_reveals_nothing(caught.value)
    assert not path.exists() and not keychain


@pytest.mark.parametrize(
    "content", [b"", KEY, b"\xff\xfe" + encode_key(KEY).encode("utf-16-le"), b"A" * 10_000]
)
def test_malformed_key_file_is_refused(
    settings: Settings, repo: Repo, tmp_path: Path, content: bytes
) -> None:
    path = write_key_file(tmp_path / "key", content)
    with pytest.raises(VaultError) as caught:
        load_or_create_key(with_key_file(settings, path), repo)
    assert_reveals_nothing(caught.value)
    assert path.read_bytes() == content


def test_key_file_cannot_be_a_folder(settings: Settings, repo: Repo, tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    with pytest.raises(VaultError):
        load_or_create_key(with_key_file(settings, folder), repo)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o620, 0o602])
def test_key_file_open_to_others_is_refused(
    settings: Settings, repo: Repo, tmp_path: Path, mode: int
) -> None:
    path = write_key_file(tmp_path / "key", encode_key(KEY).encode(), mode)
    with pytest.raises(VaultError, match="chmod 600") as caught:
        load_or_create_key(with_key_file(settings, path), repo)
    assert_reveals_nothing(caught.value)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_private_key_file_is_accepted(
    settings: Settings, repo: Repo, tmp_path: Path, mode: int
) -> None:
    path = write_key_file(tmp_path / "key", encode_key(KEY).encode(), mode)
    assert load_or_create_key(with_key_file(settings, path), repo) == KEY


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_mounted_secret_may_be_open_but_not_point_elsewhere(
    settings: Settings, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = tmp_path / "secrets"
    mount.mkdir()
    monkeypatch.setattr("bill_collector.vault._SECRET_MOUNT", mount)
    text = encode_key(KEY).encode()
    mounted = write_key_file(mount / "key", text, 0o444)
    assert load_or_create_key(with_key_file(settings, mounted), repo) == KEY

    outside = write_key_file(tmp_path / "key", text, 0o644)
    (mount / "link").symlink_to(outside)
    for path in (mount / "link", mount / ".." / "key"):
        with pytest.raises(VaultError):
            load_or_create_key(with_key_file(settings, path), repo)


# Keychain


def test_first_start_creates_one_key(settings: Settings, repo: Repo, keychain: Keychain) -> None:
    key = load_or_create_key(settings, repo)
    assert keychain == {MAIN: encode_key(key)}
    assert load_or_create_key(settings, repo) == key
    Vault(repo, key, clock)
    assert load_or_create_key(settings, repo) == key


def test_missing_key_with_secrets_creates_nothing(
    settings: Settings, repo: Repo, account_id: str, keychain: Keychain
) -> None:
    repo.put_secret(account_id, "session", b"sealed", NOW)  # no marker either
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert not keychain


def test_missing_key_with_a_marker_creates_nothing(
    settings: Settings, repo: Repo, keychain: Keychain
) -> None:
    Vault(repo, KEY, clock)
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert not keychain


@pytest.mark.parametrize("stored", ["garbage", encode_key(OTHER_KEY)])
def test_unusable_entry_is_refused_and_kept(
    settings: Settings, repo: Repo, keychain: Keychain, stored: str
) -> None:
    Vault(repo, KEY, clock)
    keychain[MAIN] = stored
    with pytest.raises(VaultError) as caught:
        load_or_create_key(settings, repo)
    assert_reveals_nothing(caught.value)
    assert keychain == {MAIN: stored}


def test_malformed_entry_is_not_replaced_on_first_start(
    settings: Settings, repo: Repo, keychain: Keychain
) -> None:
    keychain[MAIN] = "garbage"
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert keychain == {MAIN: "garbage"}


class PlaintextKeyring(KeyringBackend):
    """Same priority as the plaintext file backend of keyrings.alt."""

    priority = 0.5

    def __init__(self) -> None:
        """Skip the base class, which would read settings from the environment."""

    def get_password(self, service: str, username: str) -> str | None:
        raise AssertionError("used")

    def set_password(self, service: str, username: str, password: str) -> None:
        raise AssertionError("used")


class UnavailableKeyring(PlaintextKeyring):
    """Its priority raises, as when a chosen backend does not suit the system."""

    def __getattribute__(self, name: str) -> Any:
        if name == "priority":
            raise RuntimeError("no session bus")
        return super().__getattribute__(name)


@pytest.mark.parametrize(
    "backend", [fail.Keyring, null.Keyring, PlaintextKeyring, UnavailableKeyring]
)
def test_unusable_backend_points_to_the_key_file(
    settings: Settings, repo: Repo, backend: type[KeyringBackend]
) -> None:
    keyring.set_keyring(backend())
    with pytest.raises(VaultError, match="BILL_COLLECTOR_KEY_FILE") as caught:
        load_or_create_key(settings, repo)
    assert_reveals_nothing(caught.value)


def chain(monkeypatch: pytest.MonkeyPatch, *backends: KeyringBackend) -> None:
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: backends)
    keyring.set_keyring(load_keyring("keyring.backends.chainer.ChainerBackend"))


def test_chained_backends_use_only_a_secure_one(
    settings: Settings, repo: Repo, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    secure = keyring.get_keyring()
    chain(monkeypatch, PlaintextKeyring(), secure)
    assert keychain == {} and load_or_create_key(settings, repo)
    assert MAIN in keychain

    chain(monkeypatch, PlaintextKeyring(), PlaintextKeyring())
    with pytest.raises(VaultError, match="BILL_COLLECTOR_KEY_FILE"):
        load_or_create_key(settings, repo)


@pytest.mark.parametrize("operation", ["get_password", "set_password"])
def test_keychain_failure_is_reported_without_details(
    settings: Settings,
    repo: Repo,
    keychain: Keychain,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    def broken(*args: str) -> None:
        raise OSError("LEAK", *args)

    monkeypatch.setattr(keyring.get_keyring(), operation, broken)
    with pytest.raises(VaultError) as caught:
        load_or_create_key(settings, repo)
    assert_reveals_nothing(caught.value, "LEAK")
    assert not keychain


def test_backend_that_forgets_the_key_is_refused(
    settings: Settings, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keyring.get_keyring(), "set_password", lambda *args: None)
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)


# Keychain rotation


@pytest.fixture
def old_key(settings: Settings, repo: Repo, account_id: str) -> bytes:
    """The keychain key of a database that already holds a secret."""
    key = load_or_create_key(settings, repo)
    Vault(repo, key, clock).store(account_id, "credentials", VALUE)
    return key


def assert_recovers(settings: Settings, repo: Repo, account_id: str) -> bytes:
    """Startup finds the current key, settles on it, and the secret opens."""
    key = load_or_create_key(settings, repo)
    assert Vault(repo, key, clock).load(account_id, "credentials") == VALUE
    assert keyring.get_password(*MAIN) == encode_key(key)
    return key


def test_keychain_rotation(
    settings: Settings, repo: Repo, account_id: str, old_key: bytes, keychain: Keychain
) -> None:
    rotate_keychain_key(settings, repo, clock)
    new_key = assert_recovers(settings, repo, account_id)
    assert new_key != old_key
    assert keychain == {MAIN: encode_key(new_key)}
    with pytest.raises(VaultError):
        Vault(repo, old_key, clock)


class Crash(BaseException):
    """The process dies here, so no handler of ours may run."""


def crash_after(
    monkeypatch: pytest.MonkeyPatch, target: object, name: str, matches: Callable[..., bool]
) -> None:
    original = getattr(target, name)

    def step(*args: Any) -> None:
        original(*args)
        if matches(*args):
            raise Crash

    monkeypatch.setattr(target, name, step)


@pytest.mark.parametrize(
    ("step", "rotated"), [("pending", False), ("database", True), ("main", True), ("clean", True)]
)
def test_crash_after_each_rotation_step(
    settings: Settings,
    repo: Repo,
    account_id: str,
    old_key: bytes,
    step: str,
    rotated: bool,
) -> None:
    backend = keyring.get_keyring()
    with pytest.MonkeyPatch.context() as patch:
        if step == "database":
            crash_after(patch, repo, "replace_secrets", lambda *args: True)
        elif step == "clean":
            crash_after(patch, backend, "delete_password", lambda *args: True)
        else:
            entry = {"pending": PENDING, "main": MAIN}[step]
            crash_after(patch, backend, "set_password", lambda *args: args[:2] == entry)
        with pytest.raises(Crash):
            rotate_keychain_key(settings, repo, clock)

    key = assert_recovers(settings, repo, account_id)
    assert (key != old_key) is rotated
    # And whatever was left behind does not disturb the next rotation.
    rotate_keychain_key(settings, repo, clock)
    assert assert_recovers(settings, repo, account_id) not in (key, old_key)


@pytest.mark.parametrize("step", ["database", "main"])
def test_second_rotation_right_after_a_crash_never_loses_the_key(
    settings: Settings, repo: Repo, account_id: str, old_key: bytes, step: str
) -> None:
    backend = keyring.get_keyring()
    with pytest.MonkeyPatch.context() as patch:
        crash_after(patch, repo, "replace_secrets", lambda *args: True)
        with pytest.raises(Crash):
            rotate_keychain_key(settings, repo, clock)
    # Without a startup in between, `pending` holds the only copy of the current key.
    with pytest.MonkeyPatch.context() as patch:
        if step == "database":
            crash_after(patch, backend, "set_password", lambda *args: args[:2] == PENDING)
        else:
            crash_after(patch, backend, "set_password", lambda *args: args[:2] == MAIN)
        with pytest.raises(Crash):
            rotate_keychain_key(settings, repo, clock)
    assert assert_recovers(settings, repo, account_id) != old_key


def test_keychain_that_forgets_pending_stops_rotation_in_time(
    settings: Settings,
    repo: Repo,
    account_id: str,
    old_key: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring.get_keyring(), "set_password", lambda *args: None)
    with pytest.raises(VaultError):
        rotate_keychain_key(settings, repo, clock)
    assert assert_recovers(settings, repo, account_id) == old_key


def test_leftover_pending_does_not_fail_a_finished_rotation(
    settings: Settings,
    repo: Repo,
    account_id: str,
    old_key: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def locked(*args: str) -> None:
        raise OSError

    monkeypatch.setattr(keyring.get_keyring(), "delete_password", locked)
    rotate_keychain_key(settings, repo, clock)
    assert assert_recovers(settings, repo, account_id) != old_key


def test_keychain_rotation_is_refused_with_a_key_file(
    settings: Settings, repo: Repo, tmp_path: Path, keychain: Keychain
) -> None:
    path = write_key_file(tmp_path / "key", encode_key(KEY).encode())
    with pytest.raises(VaultError):
        rotate_keychain_key(with_key_file(settings, path), repo, clock)
    assert not keychain
    assert path.read_bytes() == encode_key(KEY).encode()
