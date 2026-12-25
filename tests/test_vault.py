import base64
import os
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

from bill_collector import vault
from bill_collector.config import Settings
from bill_collector.storage.repo import (
    VAULT_MARKER,
    Account,
    NotFoundError,
    Repo,
    SecretKind,
    open_database,
)
from bill_collector.vault import (
    Vault,
    VaultError,
    check_key,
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

DATABASE_ID = "0123456789abcdef" * 2

type Keychain = dict[tuple[str, str], str]


def main_entry(repo: Repo) -> tuple[str, str]:
    return f"bill-collector:{database_id(repo)}", "master-key"


def pending_entry(repo: Repo) -> tuple[str, str]:
    return f"bill-collector-pending:{database_id(repo)}", "master-key"


def database_id(repo: Repo) -> str:
    stored = repo.get_meta("database-id")
    assert stored is not None
    return stored.decode()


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
    return [repo.add_account(home.id, "simulated", name) for name in ("A", "B")]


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
        {1: HIDDEN},
        {"password": HIDDEN, "extra": [({"a": {None: 1}},)]},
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


def test_marker_of_another_process_is_not_overwritten(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    Vault(repo, KEY, clock)
    with monkeypatch.context() as patch:
        # What a process sees that looked just before the other one wrote.
        patch.setattr(repo, "get_meta", lambda key: None)
        with pytest.raises(VaultError):
            Vault(repo, OTHER_KEY, clock)
    Vault(repo, KEY, clock)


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
    repo.set_meta("database-id", DATABASE_ID.encode())
    keychain[main_entry(repo)] = encode_key(OTHER_KEY)
    path = write_key_file(tmp_path / "key", encode_key(KEY).encode() + b"\n")
    assert load_or_create_key(with_key_file(settings, path), repo) == KEY


def test_key_given_instead_of_a_path_is_not_shown(settings: Settings, repo: Repo) -> None:
    mistaken = with_key_file(settings, Path(encode_key(KEY)))
    with pytest.raises(VaultError, match="BILL_COLLECTOR_KEY_FILE") as caught:
        load_or_create_key(mistaken, repo)
    assert_reveals_nothing(caught.value)
    assert encode_key(KEY) not in repr(mistaken)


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


def test_unreadable_key_file_is_not_called_missing(
    settings: Settings, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As in a container whose user may not read the owner's file."""

    def denied(*args: Any, **options: Any) -> Any:
        raise PermissionError

    path = write_key_file(tmp_path / "key", encode_key(KEY).encode())
    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(VaultError, match=r"cannot be read by this user( \(UID \d+\))?$"):
        load_or_create_key(with_key_file(settings, path), repo)
    monkeypatch.setattr("bill_collector.vault._SECRET_MOUNT", tmp_path)
    with pytest.raises(VaultError, match=r"compose\.yaml"):
        load_or_create_key(with_key_file(settings, path), repo)


def test_new_key_file_is_flushed_and_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flushed: list[int] = []
    real = os.fsync

    def fsync(descriptor: int) -> None:
        flushed.append(os.fstat(descriptor).st_size)
        real(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    vault.write_key_file(tmp_path / "key", KEY)
    # The whole key, not an empty file, was there when it was flushed.
    assert flushed[0] == 45
    assert vault.read_key_file(tmp_path / "key") == KEY


@pytest.mark.parametrize("killed", [True, False])
def test_interrupted_key_file_leaves_no_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, killed: bool
) -> None:
    """The final name appears only with the whole key behind it."""
    path, seen = tmp_path / "key", list[bool]()
    real = os.fsync

    def look(descriptor: int) -> None:
        seen.append(path.exists())
        real(descriptor)
        if killed:
            raise Crash

    monkeypatch.setattr(os, "fsync", look)
    if killed:
        with pytest.raises(Crash):
            vault.write_key_file(path, KEY)
        assert not path.exists()
    else:
        vault.write_key_file(path, KEY)
        assert vault.read_key_file(path) == KEY
        assert [item.name for item in tmp_path.iterdir()] == ["key"]
    assert seen[0] is False


@pytest.mark.skipif(sys.platform == "win32", reason="Windows renames without replacing")
def test_new_key_file_without_links_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def link(old: Path, new: Path) -> None:
        if (tmp_path / "taken").name == Path(new).name:
            Path(new).write_text("precious")
        raise PermissionError

    monkeypatch.setattr(os, "link", link)
    vault.write_key_file(tmp_path / "key", KEY)
    assert vault.read_key_file(tmp_path / "key") == KEY
    with pytest.raises(VaultError, match="exists"):
        vault.write_key_file(tmp_path / "taken", KEY)
    assert (tmp_path / "taken").read_text() == "precious"
    assert {item.name for item in tmp_path.iterdir()} == {"key", "taken"}


def test_a_key_of_zeros_is_refused(tmp_path: Path) -> None:
    text = encode_key(bytes(32))
    with pytest.raises(VaultError, match="zero"):
        decode_key(text)
    path = write_key_file(tmp_path / "key", text.encode())
    with pytest.raises(VaultError, match="zero"):
        vault.read_key_file(path)


def test_empty_and_missing_places_are_told_apart(tmp_path: Path) -> None:
    empty = write_key_file(tmp_path / "empty", b"")
    with pytest.raises(VaultError, match="empty"):
        vault.read_key_file(empty)
    (tmp_path / "folder").mkdir()
    with pytest.raises(VaultError, match="Docker"):
        vault.read_key_file(tmp_path / "folder")


@pytest.mark.parametrize("fault", ["disk full", "content lost"])
def test_unusable_new_key_file_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    def full(descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    def lost(path: Path) -> bytes:
        return b""

    if fault == "disk full":
        monkeypatch.setattr(os, "fsync", full)
    else:
        monkeypatch.setattr(Path, "read_bytes", lost)
    with pytest.raises(VaultError, match="cannot write the key file"):
        vault.write_key_file(tmp_path / "key", KEY)
    assert list(tmp_path.iterdir()) == []


# Keychain


def test_checking_the_keychain_tries_it_and_cleans_up(
    keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = ("bill-collector:some-database", "master-key")
    keychain[main] = "kept"
    written: list[str] = []
    backend = type(keyring.get_keyring())
    real = backend.set_password

    def note(self: Any, service: str, username: str, password: str) -> None:
        written.append(service)
        real(self, service, username, password)

    def forget(self: Any, service: str, username: str, password: str) -> None:
        pass

    with monkeypatch.context() as patch:
        patch.setattr(backend, "set_password", note)
        vault.check_keychain()
    assert len(written) == 1 and written[0] != main[0]
    assert keychain == {main: "kept"}
    with monkeypatch.context() as patch, pytest.raises(VaultError, match="did not keep"):
        patch.setattr(backend, "set_password", forget)
        vault.check_keychain()
    monkeypatch.setattr(keyring, "get_keyring", fail.Keyring)
    with pytest.raises(VaultError, match="keychain"):
        vault.check_keychain()


def test_first_start_creates_one_key(settings: Settings, repo: Repo, keychain: Keychain) -> None:
    key = load_or_create_key(settings, repo)
    assert keychain == {main_entry(repo): encode_key(key)}
    assert load_or_create_key(settings, repo) == key
    Vault(repo, key, clock)
    assert load_or_create_key(settings, repo) == key


@pytest.mark.parametrize("known", [True, False])
def test_missing_key_with_secrets_creates_nothing(
    settings: Settings, repo: Repo, account_id: str, keychain: Keychain, known: bool
) -> None:
    if known:
        repo.set_meta("database-id", DATABASE_ID.encode())
    repo.put_secret(account_id, "session", b"sealed", NOW)  # no marker either
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert not keychain
    assert (repo.get_meta("database-id") is not None) is known


@pytest.mark.parametrize("known", [True, False])
def test_missing_key_with_a_marker_creates_nothing(
    settings: Settings, repo: Repo, keychain: Keychain, known: bool
) -> None:
    if known:
        repo.set_meta("database-id", DATABASE_ID.encode())
    Vault(repo, KEY, clock)
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert not keychain
    assert (repo.get_meta("database-id") is not None) is known


@pytest.mark.parametrize("stored", ["garbage", encode_key(OTHER_KEY)])
def test_unusable_entry_is_refused_and_kept(
    settings: Settings, repo: Repo, keychain: Keychain, stored: str
) -> None:
    repo.set_meta("database-id", DATABASE_ID.encode())
    Vault(repo, KEY, clock)
    keychain[main_entry(repo)] = stored
    with pytest.raises(VaultError) as caught:
        load_or_create_key(settings, repo)
    assert_reveals_nothing(caught.value)
    assert keychain == {main_entry(repo): stored}


def test_malformed_entry_is_not_replaced_on_first_start(
    settings: Settings, repo: Repo, keychain: Keychain
) -> None:
    repo.set_meta("database-id", DATABASE_ID.encode())
    keychain[main_entry(repo)] = "garbage"
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)
    assert keychain == {main_entry(repo): "garbage"}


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
    assert main_entry(repo) in keychain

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
    assert keyring.get_password(*main_entry(repo)) == encode_key(key)
    return key


def test_keychain_rotation(
    settings: Settings, repo: Repo, account_id: str, old_key: bytes, keychain: Keychain
) -> None:
    rotate_keychain_key(settings, repo, clock)
    new_key = assert_recovers(settings, repo, account_id)
    assert new_key != old_key
    assert keychain == {main_entry(repo): encode_key(new_key)}
    with pytest.raises(VaultError):
        Vault(repo, old_key, clock)


class Crash(BaseException):
    """The process dies here, so no handler of ours may run."""


def crash_after(
    monkeypatch: pytest.MonkeyPatch, target: object, name: str, matches: Callable[..., bool]
) -> None:
    original = getattr(target, name)

    def step(*args: Any) -> Any:
        result = original(*args)
        if matches(*args):
            raise Crash
        return result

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
            entry = {"pending": pending_entry(repo), "main": main_entry(repo)}[step]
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
            crash_after(
                patch, backend, "set_password", lambda *args: args[:2] == pending_entry(repo)
            )
        else:
            crash_after(patch, backend, "set_password", lambda *args: args[:2] == main_entry(repo))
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


def test_failed_promotion_is_explained_and_finished_later(
    settings: Settings,
    repo: Repo,
    account_id: str,
    old_key: bytes,
    keychain: Keychain,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = keyring.get_keyring()
    original = backend.set_password
    main = main_entry(repo)

    def main_is_locked(service: str, username: str, password: str) -> None:
        if (service, username) == main:
            raise OSError(password)
        original(service, username, password)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backend, "set_password", main_is_locked)
        with pytest.raises(VaultError, match="already uses the new key.*next start") as caught:
            rotate_keychain_key(settings, repo, clock)
        new_text = keychain[pending_entry(repo)]
        assert_reveals_nothing(caught.value, new_text, encode_key(old_key))

        # Still locked: startup goes on with the pending key and says so.
        assert encode_key(load_or_create_key(settings, repo)) == new_text
        [record] = caplog.records
        assert record.levelname == "WARNING"
        for hidden in (new_text, encode_key(old_key), database_id(repo)):
            assert hidden not in record.getMessage()

        # Another rotation would overwrite the only copy of the key in use.
        with pytest.raises(VaultError):
            rotate_keychain_key(settings, repo, clock)
        assert keychain[pending_entry(repo)] == new_text

    assert encode_key(assert_recovers(settings, repo, account_id)) == new_text


# One key per database


@pytest.mark.parametrize("step", ["id", "key", "marker"])
def test_crash_after_each_step_of_first_use(
    settings: Settings, repo: Repo, account_id: str, keychain: Keychain, step: str
) -> None:
    target, name = {
        "id": (repo, "ensure_database_id"),
        "key": (keyring.get_keyring(), "set_password"),
        "marker": (repo, "ensure_marker"),
    }[step]
    with pytest.MonkeyPatch.context() as patch:
        crash_after(patch, target, name, lambda *args: True)
        with pytest.raises(Crash):
            Vault(repo, load_or_create_key(settings, repo), clock)
    first_id, first_entries = database_id(repo), dict(keychain)
    assert bool(first_entries) is (step != "id")
    assert (repo.get_meta("vault-marker") is not None) is (step == "marker")

    key = load_or_create_key(settings, repo)
    Vault(repo, key, clock).store(account_id, "credentials", VALUE)
    assert assert_recovers(settings, repo, account_id) == key
    assert database_id(repo) == first_id
    assert keychain == (first_entries or {main_entry(repo): encode_key(key)})


def test_databases_of_one_user_rotate_independently(
    settings: Settings, repo: Repo, account_id: str, old_key: bytes, tmp_path: Path
) -> None:
    engine = open_database(tmp_path / "second")
    try:
        other = Repo(engine)
        home = other.add_household("Home")
        other_account = other.add_account(home.id, "simulated", "A").id
        other_key = load_or_create_key(settings, other)
        Vault(other, other_key, clock).store(other_account, "credentials", VALUE)
        assert other_key != old_key

        rotate_keychain_key(settings, repo, clock)
        new_key = assert_recovers(settings, repo, account_id)
        assert assert_recovers(settings, other, other_account) == other_key

        rotate_keychain_key(settings, other, clock)
        assert assert_recovers(settings, other, other_account) not in (other_key, new_key)
        assert assert_recovers(settings, repo, account_id) == new_key
    finally:
        engine.dispose()


@pytest.mark.parametrize("damage", ["malformed", "lost"])
def test_fresh_key_after_a_reset(
    settings: Settings,
    repo: Repo,
    account_id: str,
    old_key: bytes,
    keychain: Keychain,
    damage: str,
) -> None:
    old_entry = main_entry(repo)
    keychain.clear()
    if damage == "malformed":
        keychain[old_entry] = "garbage"
    with pytest.raises(VaultError):
        load_or_create_key(settings, repo)

    repo.reset_secrets()

    key = load_or_create_key(settings, repo)
    vault = Vault(repo, key, clock)
    assert key != old_key and main_entry(repo) != old_entry
    assert vault.load(account_id, "credentials") is None
    vault.store(account_id, "credentials", VALUE)
    assert assert_recovers(settings, repo, account_id) == key


def test_a_sign_in_is_stored_as_a_whole(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = repo.add_account(home.id, "simulated", "Main")
    vault = Vault(repo, KEY, clock)
    vault.store_sign_in(account.id, {"password": HIDDEN}, {"token": "t"})
    assert vault.load(account.id, "credentials") == {"password": HIDDEN}
    assert vault.load(account.id, "session") == {"token": "t"}
    with pytest.raises(VaultError):
        vault.store_sign_in(account.id, {"password": "other"}, {"token": object()})
    assert vault.load(account.id, "credentials") == {"password": HIDDEN}


# Looking without changing


def assert_only_read(settings: Settings, repo: Repo, keychain: Keychain, opens: bool) -> None:
    before = dict(keychain), repo.get_meta(VAULT_MARKER), repo.get_meta("database-id")
    if opens:
        check_key(settings, repo)
    else:
        with pytest.raises(VaultError) as caught:
            check_key(settings, repo)
        assert_reveals_nothing(caught.value)
    assert (dict(keychain), repo.get_meta(VAULT_MARKER), repo.get_meta("database-id")) == before


def test_nothing_saved_needs_no_key(settings: Settings, repo: Repo, keychain: Keychain) -> None:
    assert_only_read(settings, repo, keychain, opens=True)
    assert not keychain


def test_saved_secrets_without_a_marker_open_with_no_key(
    settings: Settings, repo: Repo, account_id: str, keychain: Keychain
) -> None:
    repo.put_secret(account_id, "credentials", b"sealed", clock())
    assert_only_read(settings, repo, keychain, opens=False)


@pytest.mark.parametrize("where", ["current", "pending", "a copy", "gone"])
def test_looking_for_the_key_in_the_keychain(
    settings: Settings, repo: Repo, keychain: Keychain, where: str
) -> None:
    Vault(repo, load_or_create_key(settings, repo), clock)
    service, user = main_entry(repo)
    key = keychain.pop((service, user))
    keychain[service, user] = encode_key(OTHER_KEY)
    if where == "current":
        keychain[service, user] = key
    elif where == "pending":
        keychain[pending_entry(repo)] = key
    elif where == "a copy":
        keychain[f"master-key@{service}", user] = key
    assert_only_read(settings, repo, keychain, opens=where != "gone")


def test_a_database_that_never_used_the_keychain(
    settings: Settings, repo: Repo, keychain: Keychain
) -> None:
    Vault(repo, KEY, clock)
    assert_only_read(settings, repo, keychain, opens=False)


@pytest.mark.parametrize("key", [KEY, OTHER_KEY])
def test_looking_at_the_key_file(
    settings: Settings, repo: Repo, tmp_path: Path, keychain: Keychain, key: bytes
) -> None:
    Vault(repo, KEY, clock)
    path = write_key_file(tmp_path / "key", encode_key(key).encode())
    assert_only_read(with_key_file(settings, path), repo, keychain, opens=key == KEY)
