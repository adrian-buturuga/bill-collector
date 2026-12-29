import asyncio
import errno
import io
import os
import pkgutil
import re
import shutil
import signal
import socket
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import keyring
import pytest
from alembic import command
from alembic.config import Config
from filelock import FileLock
from keyring.core import load_keyring
from sqlalchemy.exc import OperationalError

from bill_collector import cli, serving
from bill_collector.config import Settings
from bill_collector.domain.bills import LocationFacts
from bill_collector.storage import backup
from bill_collector.storage.repo import AccountState, Repo, WebSession, open_database
from bill_collector.vault import (
    Vault,
    VaultError,
    decode_key,
    encode_key,
    generate_key,
    load_or_create_key,
    read_key_file,
)

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
TIME_LIMIT = 10
HIDDEN = "correct-horse-battery"
ANYWHERE = ".".join("0000")
OTHER_HOST = '["localhost", "192.168.1.5"]'
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
# Commands that change data, which must not run beside "serve".
CHANGING = ["rotate-key", "reset-admin", "reset-credentials"]

type Keychain = dict[tuple[str, str], str]


def clock() -> datetime:
    return NOW


class Home:
    """An installation, reached the way its owner would."""

    def __init__(self, folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.folder = folder
        self.data = folder / "data"
        self.key = folder / "old.key"
        self.new = folder / "new.key"
        self._capsys = capsys

    def run(self, *args: str | Path) -> tuple[int, str]:
        """The exit code and everything printed; no command may print a key."""
        try:
            code = cli.main([str(arg) for arg in args])
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else -1
        printed = self._capsys.readouterr()
        text = printed.out + printed.err
        assert "Traceback" not in text
        assert not re.search(r"[A-Za-z0-9_-]{43}=", text)
        assert HIDDEN not in text
        return code, " ".join(text.split())

    def use[T](self, action: Callable[[Repo], T]) -> T:
        engine = open_database(self.data)
        try:
            return action(Repo(engine))
        finally:
            engine.dispose()

    def fill(self, key: bytes) -> None:
        """An administrator who is signed in, and an account with a bill address and secrets."""

        def write(repo: Repo) -> None:
            home = repo.add_household("Home")
            account = repo.add_account(home.id, "simulated", "Power")
            repo.save_locations(account.id, [LocationFacts("place", "1 Example Street", ())], NOW)
            repo.set_state(account.id, AccountState.OK)
            vault = Vault(repo, key, clock)
            vault.store(account.id, "credentials", {"password": HIDDEN})
            vault.store(account.id, "session", {"token": HIDDEN})
            repo.create_admin("hash", NOW)
            assert repo.add_session(WebSession("token-hash", "csrf", NOW, NOW), "hash")

        self.use(write)

    def opens_with(self, key: bytes) -> bool:
        """Whether this key opens every secret."""

        def read(repo: Repo) -> bool:
            try:
                vault = Vault(repo, key, clock)
            except VaultError:
                return False
            account = repo.list_accounts()[0].id
            return vault.load(account, "credentials") == {"password": HIDDEN} and vault.load(
                account, "session"
            ) == {"token": HIDDEN}

        return self.use(read)

    def settings(self) -> Settings:
        return Settings()


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in [name for name in os.environ if name.upper().startswith("BILL_COLLECTOR_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BILL_COLLECTOR_PROVIDERS", "none")
    # Where the tests keep their files must not matter; some systems have /tmp in memory.
    monkeypatch.setattr("bill_collector.files._MOUNTS", tmp_path / "no-mounts")


@pytest.fixture
def home(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Home:
    return Home(tmp_path, capsys)


@pytest.fixture
def with_file(home: Home, monkeypatch: pytest.MonkeyPatch) -> Home:
    """An installation with data and a key file."""
    assert home.run("create-key", "--out", home.key)[0] == 0
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(home.key))
    home.fill(read_key_file(home.key))
    return home


@pytest.fixture
def with_keychain(home: Home) -> Home:
    """An installation with data and its key in the (pretended) system keychain."""
    home.fill(home.use(lambda repo: load_or_create_key(home.settings(), repo)))
    return home


@pytest.fixture
def lock(home: Home) -> Iterator[None]:
    """What another process holds while it serves."""
    home.data.mkdir(exist_ok=True)
    with FileLock(home.data / "bill-collector.lock"):
        yield


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def typing(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(sys, "stdin", Terminal(text))


# The command line itself


def test_help_lists_every_command(home: Home) -> None:
    code, text = home.run("--help")
    assert code == 0
    commands = ["serve", "create-key", "rotate-key", "reset-admin", "reset-credentials", "backup"]
    commands.append("restore")
    assert all(command in text for command in commands)


def test_help_says_how_to_move_to_the_keychain(home: Home) -> None:
    code, text = home.run("reset-credentials", "--help")
    assert code == 0
    assert "from a key file to the system keychain" in text


@pytest.mark.parametrize(
    "words", [(), (HIDDEN,), ("serve", HIDDEN), ("serve", f"--key={HIDDEN}"), ("create-key",)]
)
def test_unknown_arguments_are_not_repeated(home: Home, words: tuple[str, ...]) -> None:
    code, text = home.run(*words)
    assert code == 2
    assert "--help" in text


@pytest.mark.parametrize(
    ("name", "value", "told"),
    [
        ("PORT", HIDDEN, "port"),
        ("ALLOWED_HOSTS", HIDDEN, "allowed_hosts"),
        ("WINDOW_START", "23:00", "window_start"),
        ("PROVIDERS", HIDDEN, "providers"),
    ],
)
def test_wrong_settings_are_named_without_their_value(
    home: Home, monkeypatch: pytest.MonkeyPatch, name: str, value: str, told: str
) -> None:
    monkeypatch.setenv(f"BILL_COLLECTOR_{name}", value)
    code, text = home.run("serve")
    assert code == 2
    assert told in text
    assert not home.data.exists()


_READ_FROM = "Settings are read from BILL_COLLECTOR_* environment variables."
_AS_A_LIST = 'is written as a list: ["one", "two"].'


@pytest.mark.parametrize(
    ("name", "value", "said", "hint"),
    [
        (
            "PROVIDERS",
            "pcc",
            "the valid names are: digi, engie, ppc, vodafone; or none for no provider",
            " BILL_COLLECTOR_PROVIDERS is written as names with commas between them, or none.",
        ),
        (
            "ALLOWED_HOSTS",
            '["*"]',
            "each of allowed_hosts must be a host name or address",
            f" BILL_COLLECTOR_ALLOWED_HOSTS {_AS_A_LIST}",
        ),
        (
            "TRUSTED_PROXIES",
            "proxy",
            'error parsing value for field "trusted_proxies"',
            f" BILL_COLLECTOR_TRUSTED_PROXIES {_AS_A_LIST}",
        ),
        ("PORT", "many", "valid integer", ""),
    ],
)
def test_a_wrong_setting_gets_the_hint_that_fits_it(
    home: Home, monkeypatch: pytest.MonkeyPatch, name: str, value: str, said: str, hint: str
) -> None:
    monkeypatch.setenv(f"BILL_COLLECTOR_{name}", value)
    code, text = home.run("serve")
    assert code == 2
    error, _, after = text.strip().partition(f" {_READ_FROM}")
    assert said in error
    assert after == hint


def test_unexpected_errors_are_told_without_their_text(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any) -> None:
        raise RuntimeError(HIDDEN)

    monkeypatch.setattr(cli, "back_up", broken)
    home.use(lambda repo: None)
    code, text = home.run("backup", "--out", home.folder / "copy.db")
    assert code == 1
    assert "RuntimeError" in text and "cli.py:" in text


def test_a_path_the_console_cannot_show_is_no_error(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    out = with_file.folder / "Părinți.db"
    assert cli.main(["backup", "--out", str(out)]) == 0
    assert out.is_file()


# What needs the data for itself


def bound_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    """A serve that wrongly starts must fail the test, not run until someone stops it."""
    real = serving.serve_together

    async def bounded(*args: Any, **options: Any) -> None:
        await asyncio.wait_for(real(*args, **options), TIME_LIMIT)

    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setenv("BILL_COLLECTOR_PORT", str(probe.getsockname()[1]))
    monkeypatch.setattr(cli, "serve_together", bounded)


@pytest.mark.parametrize("command", ["serve", *CHANGING])
def test_only_one_process_may_change_the_data(
    with_file: Home, lock: None, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    if command == "serve":
        bound_serving(monkeypatch)
    before = with_file.key.read_bytes()
    extra = ["--new-key-file", str(with_file.new)] if command == "rotate-key" else []
    yes = [] if command == "serve" else ["--yes"]
    code, text = with_file.run(command, *extra, *yes)
    assert code == 2
    assert "already" in text and "Stop" in text
    assert with_file.key.read_bytes() == before and not with_file.new.exists()
    assert with_file.opens_with(read_key_file(with_file.key))
    assert with_file.use(Repo.has_admin)


@pytest.mark.parametrize("command", [*CHANGING, "backup"])
def test_a_wrong_data_folder_is_not_filled(home: Home, command: str) -> None:
    extra = ["--out", home.folder / "copy.db"] if command == "backup" else ["--yes"]
    code, text = home.run(command, *extra)
    assert code == 2
    assert "BILL_COLLECTOR_DATA_DIR" in text
    assert not home.data.exists()


@pytest.mark.parametrize("command", CHANGING)
@pytest.mark.parametrize("answer", [None, "", "y\n", "no\n", "piped"])
def test_nothing_happens_without_confirmation(
    with_keychain: Home, monkeypatch: pytest.MonkeyPatch, command: str, answer: str | None
) -> None:
    # The right words, but from a pipe, where nobody has read the explanation.
    piped = io.StringIO("reset credentials\n" if command == "reset-credentials" else "yes\n")
    given = {None: io.StringIO(), "piped": piped}
    monkeypatch.setattr(sys, "stdin", given.get(answer) or Terminal(answer or ""))
    key = with_keychain.use(lambda repo: load_or_create_key(with_keychain.settings(), repo))
    code, text = with_keychain.run(command)
    assert code == 2
    assert "Nothing was changed" in text
    assert ("--yes" in text) == (answer in (None, "", "piped"))
    assert with_keychain.opens_with(key)
    assert with_keychain.use(Repo.has_admin)


# create-key


def test_create_key_writes_a_usable_key(home: Home) -> None:
    code, text = home.run("create-key", "--out", home.key)
    assert code == 0
    assert "BILL_COLLECTOR_KEY_FILE" in text and str(home.key) in text
    assert len(read_key_file(home.key)) == 32
    assert not home.data.exists()


def test_create_key_never_overwrites(home: Home) -> None:
    home.key.write_text("precious")
    code, text = home.run("create-key", "--out", home.key)
    assert code == 2
    assert "exists" in text
    assert home.key.read_text() == "precious"


@POSIX_ONLY
def test_create_key_is_private(home: Home) -> None:
    previous = os.umask(0)
    try:
        assert home.run("create-key", "--out", home.key)[0] == 0
    finally:
        os.umask(previous)
    assert stat.S_IMODE(home.key.stat().st_mode) == 0o600


def test_create_key_needs_an_existing_folder(home: Home) -> None:
    code, text = home.run("create-key", "--out", home.folder / HIDDEN / "file")
    assert code == 2
    assert "folder" in text


def test_create_key_stays_out_of_the_data_folder(home: Home) -> None:
    home.data.mkdir()
    code, text = home.run("create-key", "--out", home.data / "my.key")
    assert code == 2
    assert "outside the data" in text
    assert list(home.data.iterdir()) == []


def test_paths_are_resolved_before_the_data_folder_is_compared(home: Home) -> None:
    home.data.mkdir()
    (home.folder / "other").mkdir()
    code, text = home.run("create-key", "--out", home.folder / "other" / ".." / "data" / "k")
    assert code == 2 and "outside the data" in text
    assert list(home.data.iterdir()) == []


@POSIX_ONLY
def test_a_link_into_the_data_folder_is_followed(home: Home) -> None:
    home.data.mkdir()
    (home.folder / "link").symlink_to(home.data, target_is_directory=True)
    code, text = home.run("create-key", "--out", home.folder / "link" / "k")
    assert code == 2 and "outside the data" in text
    assert list(home.data.iterdir()) == []


@pytest.mark.parametrize("command", ["create-key", "rotate-key", "reset-credentials"])
def test_a_folder_in_place_of_the_key_is_explained(
    with_file: Home, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Docker makes one when it is started before the key exists."""
    old = read_key_file(with_file.key)
    with_file.new.mkdir()
    args: list[str | Path]
    if command == "create-key":
        args = ["--out", with_file.new]
    elif command == "rotate-key":
        args = ["--new-key-file", with_file.new, "--yes"]
    else:
        args = ["--yes"]
        monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.new))
    code, text = with_file.run(command, *args)
    assert code == 2
    assert "folder" in text and "Docker" in text and "Remove" in text
    assert with_file.new.is_dir()
    assert with_file.opens_with(old)


def test_an_empty_file_of_an_interrupted_command_is_explained(home: Home) -> None:
    home.key.touch(mode=0o600)
    code, text = home.run("create-key", "--out", home.key)
    assert code == 2
    assert "empty" in text and "delete" in text.lower()
    assert home.key.read_bytes() == b""


# In a container


@pytest.fixture
def in_container(with_file: Home, monkeypatch: pytest.MonkeyPatch) -> Home:
    """The key is mounted as a secret, everything else goes away with the container."""
    mount = with_file.folder / "secrets"
    mount.mkdir()
    with_file.key = with_file.key.rename(mount / "bill_collector_key")
    monkeypatch.setattr("bill_collector.vault._SECRET_MOUNT", mount)
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.key))
    return with_file


@pytest.mark.parametrize("yes", [[], ["--yes"]])
@pytest.mark.parametrize("place", ["tmp", "secrets"])
def test_rotation_in_a_container_never_creates_a_key(
    in_container: Home, yes: list[str], place: str
) -> None:
    new = in_container.folder / place / "new.key"
    new.parent.mkdir(exist_ok=True)
    old = read_key_file(in_container.key)
    code, text = in_container.run("rotate-key", "--new-key-file", new, *yes)
    assert code == 2
    assert "compose.yaml" in text and "--use-existing" in text and "Nothing was changed" in text
    assert not new.exists()
    assert in_container.opens_with(old)


@pytest.mark.parametrize("new", ["none", "elsewhere", "by a detour", "the same"])
def test_rotation_in_a_container_needs_another_mounted_key(in_container: Home, new: str) -> None:
    old = read_key_file(in_container.key)
    elsewhere = in_container.folder / "elsewhere.key"
    assert in_container.run("create-key", "--out", elsewhere)[0] == 0
    paths: dict[str, list[str | Path]] = {
        "none": [],
        "elsewhere": ["--new-key-file", elsewhere],
        "by a detour": ["--new-key-file", in_container.key.parent / ".." / elsewhere.name],
        "the same": ["--new-key-file", in_container.key],
    }
    code, text = in_container.run("rotate-key", *paths[new], "--use-existing", "--yes")
    assert code == 2
    assert "compose.yaml" in text
    assert in_container.opens_with(old)


def test_rotation_in_a_container_to_a_mounted_key(in_container: Home) -> None:
    new = in_container.key.with_name("new_key")
    assert in_container.run("create-key", "--out", new)[0] == 0
    args = ("rotate-key", "--new-key-file", new, "--use-existing", "--yes")
    code, text = in_container.run(*args)
    assert code == 0
    assert "compose.yaml" in text
    assert in_container.opens_with(read_key_file(new))


def test_reset_in_a_container_says_how_to_replace_a_leaked_key(in_container: Home) -> None:
    code, text = in_container.run("reset-credentials")
    assert code == 2
    assert f"stays in use: {in_container.key}" in text and "compose.yaml" in text
    # The setting never changes there.
    assert "BILL_COLLECTOR_KEY_FILE" not in text


def test_reset_in_a_container_never_creates_a_key(in_container: Home) -> None:
    old = read_key_file(in_container.key)
    moved = in_container.key.rename(in_container.folder / "moved")
    code, text = in_container.run("reset-credentials", "--yes")
    assert code == 2
    assert "compose.yaml" in text and "Nothing was changed" in text
    assert not in_container.key.exists() and moved.exists()
    assert in_container.opens_with(old)


@pytest.mark.parametrize("command", ["create-key", "rotate-key", "reset-credentials"])
def test_no_key_is_made_where_it_would_vanish(
    with_file: Home, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    old = read_key_file(with_file.key)
    args: list[str | Path] = ["--yes"]
    if command == "create-key":
        args = ["--out", with_file.new]
    elif command == "rotate-key":
        args += ["--new-key-file", with_file.new]
    else:
        monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.new))
    monkeypatch.setattr(cli, "is_short_lived", lambda path, *, in_container: True)
    code, text = with_file.run(command, *args)
    assert code == 2
    assert "would be lost" in text
    assert not with_file.new.exists()
    assert with_file.opens_with(old)


# rotate-key


def test_rotation_help_warns_about_old_keys(home: Home) -> None:
    assert "Never go back to a key" in home.run("rotate-key", "--help")[1]


def test_rotation_with_a_key_file(with_file: Home) -> None:
    old = read_key_file(with_file.key)
    code, text = with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")
    assert code == 0
    assert "older backups" in text
    assert f"BILL_COLLECTOR_KEY_FILE to {with_file.new}" in text
    assert read_key_file(with_file.key) == old
    assert with_file.opens_with(read_key_file(with_file.new))
    assert not with_file.opens_with(old)


def test_rotation_in_the_keychain(
    with_keychain: Home, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = decode_key(next(iter(keychain.values())))
    typing(monkeypatch, "yes\n")
    code, text = with_keychain.run("rotate-key")
    assert code == 0
    assert "copy" in text and "keychain" in text and "Older backups" in text
    (stored,) = keychain.values()
    assert decode_key(stored) != before
    assert with_keychain.opens_with(decode_key(stored))


def test_rotation_on_windows_removes_the_old_key(
    windows: Any, with_keychain: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    ((_, before),) = windows.entries.values()
    code, text = with_keychain.run("rotate-key", "--yes")
    assert code == 0
    assert "old key was removed" in text and "still" not in text.split("Their bills")[1]
    assert windows.holding(before) == set() and len(windows.entries) == 1


def test_rotation_says_where_an_old_key_remains(
    windows: Any, with_keychain: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    ((main, (_, before)),) = windows.entries.items()

    def refuse(function: str, target: str) -> None:
        if function == "CredDelete" and "@" in target:
            raise windows.error(5, function)

    monkeypatch.setattr(windows, "before", refuse)
    code, text = with_keychain.run("rotate-key", "--yes")
    # The rotation itself counts.
    assert code == 0 and "now use the new key" in text
    assert "was removed" not in text
    assert f"master-key@{main}" in text and "old key" in text and "delete" in text.lower()
    assert windows.holding(before) == {f"master-key@{main}"}
    assert with_keychain.opens_with(decode_key(windows.entries[main][1]))


def test_rotation_from_the_keychain_to_a_file(with_keychain: Home) -> None:
    code, text = with_keychain.run("rotate-key", "--new-key-file", with_keychain.new, "--yes")
    assert code == 0
    assert "BILL_COLLECTOR_KEY_FILE" in text
    assert with_keychain.opens_with(read_key_file(with_keychain.new))


def test_rotation_with_a_key_file_needs_a_new_file(with_file: Home) -> None:
    code, text = with_file.run("rotate-key", "--yes")
    assert code == 2
    assert "--new-key-file" in text
    assert with_file.opens_with(read_key_file(with_file.key))


@pytest.mark.parametrize("existing", ["new", "old"])
def test_rotation_never_overwrites_a_key_file(with_file: Home, existing: str) -> None:
    path = with_file.new if existing == "new" else with_file.key
    if existing == "new":
        path.write_text(encode_key(generate_key()))
    before = path.read_bytes()
    code, text = with_file.run("rotate-key", "--new-key-file", path, "--yes")
    assert code == 2
    assert "exists" in text
    assert path.read_bytes() == before
    assert with_file.opens_with(read_key_file(with_file.key))


def test_rotation_keeps_the_key_out_of_the_data_folder(with_file: Home) -> None:
    code, text = with_file.run("rotate-key", "--new-key-file", with_file.data / "n.key", "--yes")
    assert code == 2
    assert "outside the data" in text
    assert not (with_file.data / "n.key").exists()


def test_rotation_can_use_a_key_file_made_before(with_file: Home) -> None:
    assert with_file.run("create-key", "--out", with_file.new)[0] == 0
    made = read_key_file(with_file.new)
    code, _ = with_file.run(
        "rotate-key", "--new-key-file", with_file.new, "--use-existing", "--yes"
    )
    assert code == 0
    assert read_key_file(with_file.new) == made
    assert with_file.opens_with(made)


@pytest.mark.parametrize("new", ["the old one", "missing", "damaged"])
def test_rotation_refuses_an_unusable_new_key(with_file: Home, new: str) -> None:
    if new == "the old one":
        with_file.new.write_bytes(with_file.key.read_bytes())
        with_file.new.chmod(0o600)
    elif new == "damaged":
        with_file.new.touch(mode=0o600)
    code, _ = with_file.run(
        "rotate-key", "--new-key-file", with_file.new, "--use-existing", "--yes"
    )
    assert code == 2
    assert with_file.opens_with(read_key_file(with_file.key))


class Crash(BaseException):
    """The process ends here, as far as the data can tell."""


@pytest.mark.parametrize(
    ("place", "when", "in_force"),
    [
        ("bill_collector.vault.os.open", "after", "old"),
        ("bill_collector.vault.os.fsync", "before", "old"),
        ("bill_collector.cli.write_key_file", "before", "old"),
        ("bill_collector.cli.write_key_file", "after", "old"),
        ("bill_collector.cli.Vault.rotate", "before", "old"),
        ("bill_collector.storage.repo.Repo.replace_secrets", "before", "old"),
        ("bill_collector.storage.repo.Repo.replace_secrets", "after", "new"),
        ("bill_collector.cli.Vault.rotate", "after", "new"),
    ],
)
def test_a_crash_during_rotation_leaves_a_usable_key(
    with_file: Home, monkeypatch: pytest.MonkeyPatch, place: str, when: str, in_force: str
) -> None:
    owner, _, name = place.rpartition(".")
    target: Any = pkgutil.resolve_name(owner)
    real = getattr(target, name)

    def step(*args: Any, **options: Any) -> Any:
        if when == "after":
            real(*args, **options)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(target, name, step)
        with pytest.raises(Crash):
            cli.main(["rotate-key", "--new-key-file", str(with_file.new), "--yes"])
    usable = with_file.new if in_force == "new" else with_file.key
    assert with_file.opens_with(read_key_file(usable))
    # Trying again never destroys the key in force, and says how to go on.
    code, text = with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")
    if code == 2:
        assert "--use-existing" in text
    assert with_file.opens_with(
        read_key_file(with_file.new if code == 0 or in_force == "new" else with_file.key)
    )


def test_a_finished_rotation_is_recognised(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command was cut short after the database had changed over."""
    assert with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")[0] == 0
    code, text = with_file.run(
        "rotate-key", "--new-key-file", with_file.new, "--use-existing", "--yes"
    )
    assert code == 0
    assert f"BILL_COLLECTOR_KEY_FILE to {with_file.new}" in text
    assert with_file.opens_with(read_key_file(with_file.new))


def test_a_failed_rotation_says_which_key_is_valid(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any) -> None:
        raise OSError(HIDDEN)

    with monkeypatch.context() as patch:
        patch.setattr(Repo, "replace_secrets", full)
        code, text = with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")
    assert code == 1
    assert f"still uses {with_file.key}" in text
    assert with_file.opens_with(read_key_file(with_file.key))


# reset-credentials


def assert_reset(home: Home) -> None:
    def check(repo: Repo) -> None:
        assert repo.list_secrets() == []
        assert [a.state for a in repo.list_accounts()] == [AccountState.ACTION_REQUIRED]
        assert [place.label for place in repo.list_locations()] == ["1 Example Street"]
        assert repo.has_admin()
        # The next start finds the key the database now expects.
        Vault(repo, load_or_create_key(home.settings(), repo), clock)

    home.use(check)


@pytest.mark.parametrize("exists", [True, False])
def test_reset_says_first_whether_the_key_changes(with_file: Home, exists: bool) -> None:
    if not exists:
        with_file.key.unlink()
    code, text = with_file.run("reset-credentials")
    assert code == 2 and "Nothing was changed" in text
    assert with_file.key.exists() == exists
    if exists:
        assert f"stays in use: {with_file.key}" in text
        assert "somebody else may have" in text and "create-key" in text
    else:
        assert f"new key will be made in {with_file.key}" in text


def test_reset_needs_a_keychain_that_can_be_written(
    with_keychain: Home, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = decode_key(next(iter(keychain.values())))

    def read_only(*args: Any) -> None:
        raise RuntimeError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr(type(keyring.get_keyring()), "set_password", read_only)
        code, text = with_keychain.run("reset-credentials", "--yes")
    assert code == 2
    assert "Nothing was changed" in text
    assert with_keychain.opens_with(key)


def test_reset_with_a_lost_keychain_entry(
    with_keychain: Home, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    keychain.clear()
    typing(monkeypatch, "reset credentials\n")
    code, text = with_keychain.run("reset-credentials")
    assert code == 0
    assert "saved passwords" in text and "bills" in text
    assert_reset(with_keychain)
    assert len(keychain) == 1


def test_reset_needs_more_than_a_yes(with_keychain: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    typing(monkeypatch, "yes\n")
    assert with_keychain.run("reset-credentials")[0] == 2
    assert len(with_keychain.use(Repo.list_secrets)) == 2


def test_reset_creates_the_missing_key_file(with_file: Home) -> None:
    with_file.key.unlink()
    code, text = with_file.run("reset-credentials", "--yes")
    assert code == 0
    assert str(with_file.key) in text
    assert_reset(with_file)


def test_reset_uses_a_new_key_file(with_file: Home) -> None:
    with_file.key.unlink()
    assert with_file.run("create-key", "--out", with_file.key)[0] == 0
    before = with_file.key.read_bytes()
    assert with_file.run("reset-credentials", "--yes")[0] == 0
    assert with_file.key.read_bytes() == before
    assert_reset(with_file)


@pytest.mark.parametrize("why", ["damaged", "no folder", "a key instead of a path"])
def test_reset_changes_nothing_without_a_new_key(
    with_file: Home, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    monkeypatch.chdir(with_file.folder)
    old = read_key_file(with_file.key)
    if why == "damaged":
        with_file.key.write_text("damaged")
    elif why == "no folder":
        monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.folder / "none" / "k"))
    else:
        monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", encode_key(generate_key()))
    files = set(with_file.folder.iterdir())
    code, text = with_file.run("reset-credentials", "--yes")
    assert code == 2
    assert "Nothing was changed" in text
    assert set(with_file.folder.iterdir()) == files
    assert with_file.opens_with(old)


def test_reset_changes_nothing_while_the_keychain_is_locked(
    with_keychain: Home, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key may not be lost at all."""

    def locked() -> None:
        raise RuntimeError("locked")

    key = decode_key(next(iter(keychain.values())))
    with monkeypatch.context() as patch:
        patch.setattr("keyring.get_keyring", locked)
        code, text = with_keychain.run("reset-credentials", "--yes")
    assert code == 2
    assert "Nothing was changed" in text
    assert with_keychain.opens_with(key)


def test_moving_from_a_key_file_to_the_keychain(
    with_file: Home, keychain: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BILL_COLLECTOR_KEY_FILE")
    assert with_file.run("reset-credentials", "--yes")[0] == 0
    assert_reset(with_file)
    assert len(keychain) == 1
    assert with_file.key.is_file()


# reset-admin


def test_reset_admin_ends_every_session(with_file: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    typing(monkeypatch, "yes\n")
    code, text = with_file.run("reset-admin")
    assert code == 0
    assert "setup token" in text
    assert not with_file.use(Repo.has_admin)
    assert with_file.use(lambda repo: repo.get_session("token-hash")) is None
    assert with_file.opens_with(read_key_file(with_file.key))


# backup


def test_backup_beside_a_running_app(with_file: Home, lock: None) -> None:
    out = with_file.folder / "copy.db"
    engine = open_database(with_file.data)
    try:
        # Not yet in the main file, only in the write-ahead log.
        Repo(engine).add_household("Written just now")
        code, text = with_file.run("backup", "--out", out)
    finally:
        engine.dispose()
    assert code == 0
    assert "key" in text
    with closing(sqlite3.connect(out)) as copy:
        names = {row[0] for row in copy.execute("SELECT name FROM household")}
    assert names == {"Home", "Written just now"}
    content = out.read_bytes()
    key = read_key_file(with_file.key)
    assert key not in content and encode_key(key).encode() not in content


def test_backup_never_overwrites(with_file: Home) -> None:
    out = with_file.folder / "copy.db"
    out.write_text("precious")
    code, text = with_file.run("backup", "--out", out)
    assert code == 2
    assert "exists" in text
    assert out.read_text() == "precious"


def test_a_partial_file_of_a_killed_backup_is_pointed_out(with_file: Home) -> None:
    ours = with_file.folder / ".copy.db.abc123.tmp"
    other = with_file.folder / ".other.db.abc123.tmp"
    for path in (ours, other):
        path.write_text("bills")
    code, text = with_file.run("backup", "--out", with_file.folder / "copy.db")
    assert code == 0
    # It may belong to a backup that is running, so it is not removed.
    assert ours.exists() and str(ours) in text and "delete" in text
    assert str(other) not in text
    assert "hidden" in with_file.run("backup", "--help")[1]


@pytest.mark.parametrize("out", ["none/copy.db", "data/bill-collector.db-wal"])
def test_backup_refuses_a_useless_place(with_file: Home, out: str) -> None:
    code, _ = with_file.run("backup", "--out", with_file.folder / out)
    assert code == 2
    assert not (with_file.folder / out).exists()


# restore


def data_files(home: Home) -> dict[str, bytes]:
    found = (path for path in home.data.rglob("*") if path.is_file())
    return {
        path.relative_to(home.data).as_posix(): path.read_bytes()
        for path in found
        if path.name != "bill-collector.lock"
    }


def households(home: Home) -> list[str]:
    return home.use(lambda repo: sorted(found.name for found in repo.list_households()))


def backed_up(home: Home) -> Path:
    """A backup of the installation as it is, which then changes."""
    out = home.folder / "backup.db"
    assert home.run("backup", "--out", out)[0] == 0
    home.use(lambda repo: repo.add_household("Later"))
    return out


def restored_from(home: Home, backup_file: Path) -> str:
    code, text = home.run("restore", backup_file, "--yes")
    assert code == 0, text
    assert "Restored." in text
    return text


def assert_refused(home: Home, backup_file: Path) -> str:
    before = data_files(home)
    code, text = home.run("restore", backup_file, "--yes")
    assert code == 2, text
    assert "Nothing was changed" in text and "Restored." not in text
    assert data_files(home) == before
    return text


def test_restore(with_file: Home) -> None:
    out = backed_up(with_file)

    text = restored_from(with_file, out)

    assert households(with_file) == ["Home"]
    assert with_file.use(lambda repo: repo.get_session("token-hash")) is None
    assert with_file.use(Repo.admin_password_hash) == "hash"
    assert with_file.opens_with(read_key_file(with_file.key))
    [kept] = with_file.data.glob("bill-collector.before-restore-*.db")
    assert str(kept.resolve()) in text
    assert "password from the backup" in text and "sign in again" in text
    assert "Example Street" not in text


def test_the_data_from_before_can_be_restored_again(with_file: Home) -> None:
    restored_from(with_file, backed_up(with_file))
    [kept] = with_file.data.glob("bill-collector.before-restore-*.db")
    restored_from(with_file, kept)
    assert households(with_file) == ["Home", "Later"]


def test_restore_into_an_empty_data_folder(with_file: Home) -> None:
    out = backed_up(with_file)
    shutil.rmtree(with_file.data)

    text = restored_from(with_file, out)

    assert households(with_file) == ["Home"]
    assert "no database" in text and "before-restore" not in text


@pytest.mark.parametrize("answer", ["yes", "no", None])
def test_restore_asks_first_and_names_both_dates(
    with_file: Home, monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    out = backed_up(with_file)
    made = datetime(2026, 11, 5, 14, 30, tzinfo=UTC).timestamp()
    os.utime(out, (made, made))
    used = datetime(2026, 12, 20, 9, 15, tzinfo=UTC).timestamp()
    for path in with_file.data.glob("bill-collector.db*"):
        os.utime(path, (used, used))
    before = data_files(with_file)
    if answer is None:
        monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    else:
        typing(monkeypatch, f"{answer}\n")

    code, text = with_file.run("restore", out)

    assert "2026-11-05 14:30 UTC" in text and "2026-12-20 09:15 UTC" in text
    assert str(out) in text and str(with_file.data) in text
    if answer == "yes":
        assert code == 0 and households(with_file) == ["Home"]
    else:
        assert code == 2 and "Nothing was changed" in text
        assert data_files(with_file) == before
    assert not list(with_file.data.glob(".*.tmp"))


def test_restore_is_refused_while_the_application_runs(with_file: Home) -> None:
    out = backed_up(with_file)
    with FileLock(with_file.data / "bill-collector.lock"):
        assert "Stop it first" in assert_refused(with_file, out)


def test_restore_is_refused_while_a_file_is_in_use(with_file: Home) -> None:
    out = backed_up(with_file)
    with closing(sqlite3.connect(with_file.data / "bill-collector.db")) as viewer:
        viewer.execute("SELECT * FROM household").fetchall()
        assert "in use" in assert_refused(with_file, out)


def altered(path: Path, statement: str) -> None:
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute(statement)


def test_restore_refuses_a_damaged_file(with_file: Home) -> None:
    out = backed_up(with_file)
    out.write_bytes(out.read_bytes()[:5000])
    assert "damaged" in assert_refused(with_file, out)


def test_restore_refuses_a_file_from_a_newer_version(with_file: Home) -> None:
    out = backed_up(with_file)
    altered(out, "UPDATE alembic_version SET version_num = 'from-the-future'")
    assert "newer version" in assert_refused(with_file, out)


@pytest.mark.parametrize("statement", ["CREATE TABLE other (value)", None], ids=["other", "empty"])
def test_restore_refuses_another_database(with_file: Home, statement: str | None) -> None:
    out = with_file.folder / "other.db"
    if statement is None:
        out.touch()
    else:
        altered(out, statement)
    assert "not a database of Bill Collector" in assert_refused(with_file, out)


def test_restore_refuses_a_missing_file(with_file: Home) -> None:
    assert "no such file" in assert_refused(with_file, with_file.folder / "none.db")


def test_restore_takes_an_older_layout_without_upgrading_it(home: Home) -> None:
    out = home.folder / "old.db"
    config = Config()
    config.set_main_option("script_location", "bill_collector.storage:migrations")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{out.as_posix()}")
    command.upgrade(config, "0003")

    restored_from(home, out)

    with closing(sqlite3.connect(home.data / "bill-collector.db")) as raw:
        assert raw.execute("SELECT version_num FROM alembic_version").fetchone() == ("0003",)
    assert not list(home.data.glob("*.before-0003*"))


def test_restore_refuses_a_backup_from_before_a_new_key_file(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)
    assert with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")[0] == 0
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.new))
    keys = with_file.key.read_bytes(), with_file.new.read_bytes()

    text = assert_refused(with_file, out)

    assert "does not match" in text and "docs/backup.md" in text
    # Also true for a database that was kept by an earlier restore.
    assert "for a database that a restore kept, the one it used before that restore" in text
    assert text.index("Use the key") < text.index("--without-passwords")
    assert (with_file.key.read_bytes(), with_file.new.read_bytes()) == keys
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.key))
    text = restored_from(with_file, out)

    # The key set now is not the one that the kept database needs.
    assert "the key that it used while it was the database here" in text
    assert "Keep that key" in text and "in use now" not in text
    [kept] = with_file.data.glob("bill-collector.before-restore-*.db")
    assert_refused(with_file, kept)
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.new))
    restored_from(with_file, kept)
    assert with_file.opens_with(read_key_file(with_file.new))


def test_restore_without_the_key_file_creates_none(with_file: Home) -> None:
    out = backed_up(with_file)
    with_file.key.unlink()
    assert "missing" in assert_refused(with_file, out)
    assert not with_file.key.exists()


def test_restore_needs_no_key_for_a_backup_without_saved_passwords(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.use(lambda repo: repo.add_household("Home"))
    out = home.folder / "backup.db"
    assert home.run("backup", "--out", out)[0] == 0
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(home.key))
    restored_from(home, out)
    assert not home.key.exists()


def test_restore_refuses_a_backup_from_before_a_new_key_in_the_keychain(
    with_keychain: Home, keychain: Keychain
) -> None:
    out = backed_up(with_keychain)
    assert with_keychain.run("rotate-key", "--yes")[0] == 0
    before = dict(keychain)

    text = assert_refused(with_keychain, out)

    assert "keychain" in text and "docs/backup.md" in text
    assert keychain == before


def test_restore_never_changes_the_keychain(with_keychain: Home, keychain: Keychain) -> None:
    """Also not to finish a rotation that was cut short, as the start would."""
    out = backed_up(with_keychain)
    [(current, user)] = list(keychain)
    pending = current.replace("bill-collector:", "bill-collector-pending:")
    keychain[pending, user] = keychain.pop((current, user))
    keychain[current, user] = encode_key(generate_key())
    before = dict(keychain)

    restored_from(with_keychain, out)

    assert keychain == before


def test_backup_to_a_linked_folder_uses_the_real_one(with_file: Home) -> None:
    """A mapped drive is such a link, and SQLite cannot use one there."""
    real = with_file.folder / "real"
    real.mkdir()
    link = with_file.folder / "link"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(real), str(link))
    else:
        link.symlink_to(real)

    code, text = with_file.run("backup", "--out", link / "copy.db")

    assert code == 0
    assert str(real.resolve() / "copy.db") in text and (real / "copy.db").is_file()


def assert_passwords_are_gone(home: Home) -> None:
    def read(repo: Repo) -> None:
        assert repo.list_secrets() == []
        assert repo.get_meta("vault-marker") is None
        assert [account.state for account in repo.list_accounts()] == [AccountState.ACTION_REQUIRED]
        assert repo.get_session("token-hash") is None

    home.use(read)


def test_without_passwords_with_a_new_key_file(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)
    made = datetime(2026, 11, 5, 14, 30, tzinfo=UTC).timestamp()
    os.utime(out, (made, made))
    assert with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")[0] == 0
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(with_file.new))
    keys = with_file.key.read_bytes(), with_file.new.read_bytes()
    given = out.read_bytes()
    typing(monkeypatch, "yes\n")

    code, text = with_file.run("restore", out, "--without-passwords")

    assert code == 0, text
    assert "2026-11-05 14:30 UTC" in text and str(out) in text
    assert "bills come back" in text and "enter them again" in text
    assert "Restored." in text and "Sign in to each provider account again" in text
    assert_passwords_are_gone(with_file)
    assert households(with_file) == ["Home"]
    assert (with_file.key.read_bytes(), with_file.new.read_bytes()) == keys
    assert out.read_bytes() == given
    # The application starts with the key it has now.
    with_file.use(lambda repo: Vault(repo, read_key_file(with_file.new), clock))
    # And the database that was replaced still has its passwords.
    [kept] = with_file.data.glob("bill-collector.before-restore-*.db")
    restored_from(with_file, kept)
    assert with_file.opens_with(read_key_file(with_file.new))


def start(home: Home, password: str | None = None) -> dict[str, str] | None:
    """What a start does with the keychain; then the saved password, after storing one."""

    def open_and_read(repo: Repo) -> dict[str, str] | None:
        vault = Vault(repo, load_or_create_key(home.settings(), repo), clock)
        account = repo.list_accounts()[0].id
        if password is not None:
            vault.store(account, "credentials", {"password": password})
        return vault.load(account, "credentials")

    return home.use(open_and_read)


def kept_databases(home: Home) -> set[Path]:
    return set(home.data.glob("bill-collector.before-restore-*.db"))


def test_without_passwords_in_the_keychain_gives_the_copy_a_key_of_its_own(
    with_keychain: Home, keychain: Keychain
) -> None:
    out = backed_up(with_keychain)
    assert with_keychain.run("rotate-key", "--yes")[0] == 0
    before = dict(keychain)

    code, text = with_keychain.run("restore", out, "--without-passwords", "--yes")

    assert code == 0, text
    assert keychain == before
    assert_passwords_are_gone(with_keychain)
    assert start(with_keychain, "entered-again") == {"password": "entered-again"}
    assert len(keychain) == 2 and before.items() <= keychain.items()

    # A new key for the restored one does not lock out the kept one, or the other way round.
    assert with_keychain.run("rotate-key", "--yes")[0] == 0
    [old] = kept_databases(with_keychain)
    restored_from(with_keychain, old)
    assert start(with_keychain) == {"password": HIDDEN}
    [new] = kept_databases(with_keychain) - {old}
    restored_from(with_keychain, new)
    assert start(with_keychain) == {"password": "entered-again"}


def test_rotation_says_which_databases_share_the_entry(with_keychain: Home) -> None:
    code, text = with_keychain.run("rotate-key", "--yes")
    assert code == 0
    assert "a restore kept" in text and "unless you restored with --without-passwords" in text


def test_without_passwords_on_a_new_computer(with_keychain: Home, keychain: Keychain) -> None:
    out = backed_up(with_keychain)
    shutil.rmtree(with_keychain.data)
    keychain.clear()

    code, text = with_keychain.run("restore", out, "--without-passwords", "--yes")

    assert code == 0, text
    assert not keychain
    assert_passwords_are_gone(with_keychain)
    settings = with_keychain.settings()
    with_keychain.use(lambda repo: Vault(repo, load_or_create_key(settings, repo), clock))


def test_without_passwords_takes_an_older_layout(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = with_file.folder / "old.db"
    config = Config()
    config.set_main_option("script_location", "bill_collector.storage:migrations")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{out.as_posix()}")
    command.upgrade(config, "0001")
    altered(out, "INSERT INTO meta (key, value) VALUES ('vault-marker', x'0100')")

    code, text = with_file.run("restore", out, "--without-passwords", "--yes")

    assert code == 0, text
    with closing(sqlite3.connect(with_file.data / "bill-collector.db")) as raw:
        assert raw.execute("SELECT count(*) FROM meta WHERE key = 'vault-marker'").fetchone() == (
            0,
        )


@pytest.mark.parametrize("saved", [True, False], ids=["the key opens it", "nothing saved"])
def test_without_passwords_is_refused_when_nothing_calls_for_it(
    with_file: Home, saved: bool
) -> None:
    if not saved:
        with_file.use(Repo.reset_secrets)
    out = backed_up(with_file)
    before = data_files(with_file)
    code, text = with_file.run("restore", out, "--without-passwords", "--yes")
    assert code == 2 and "without --without-passwords" in text and "Nothing was changed" in text
    assert data_files(with_file) == before


def test_without_passwords_needs_a_confirmation(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)
    with_file.key.unlink()
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    before = data_files(with_file)
    code, text = with_file.run("restore", out, "--without-passwords")
    assert code == 2 and "--yes" in text and "Nothing was changed" in text
    assert data_files(with_file) == before and not with_file.key.exists()


def test_without_passwords_waits_for_the_keychain(
    with_keychain: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the key would open it is not known, so nothing is given up."""
    out = backed_up(with_keychain)
    keyring.set_keyring(load_keyring("keyring.backends.fail.Keyring"))
    before = data_files(with_keychain)
    code, text = with_keychain.run("restore", out, "--without-passwords", "--yes")
    assert code == 2 and "Try again" in text
    assert data_files(with_keychain) == before


def test_a_check_that_cannot_be_made_is_explained(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)

    def fail(*args: object) -> None:
        raise OperationalError("PRAGMA", None, sqlite3.OperationalError("disk is full"))

    monkeypatch.setattr(cli, "check_key", fail)
    text = assert_refused(with_file, out)
    assert "could not be checked" in text and "free space" in text


def test_a_running_application_is_noticed_before_any_question(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)
    typing(monkeypatch, "yes\n")
    with FileLock(with_file.data / "bill-collector.lock"):
        code, text = with_file.run("restore", out)
    assert code == 2 and "already running" in text
    assert "replaces" not in text and sys.stdin.read() == "yes\n"


def test_a_failure_midway_names_what_is_left(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = backed_up(with_file)
    real = os.replace

    def replace(source: Path, target: Path) -> None:
        if target.name == "bill-collector.db" and source.name.startswith(".bill"):
            raise OSError(errno.ENOSPC, "No space left on device")
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)
    code, text = with_file.run("restore", out, "--yes")
    [kept] = with_file.data.glob("bill-collector.before-restore-*.db")
    assert code == 2 and str(kept.resolve()) in text and "free space" in text.lower()
    assert "complete" not in text
    assert households(with_file) == ["Home", "Later"]


def test_reset_credentials_names_the_data_folder_before_asking(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    typing(monkeypatch, "no\n")
    code, text = with_file.run("reset-credentials")
    assert code == 2 and str(with_file.data.resolve()) in text


# serve, up to where the server starts


@pytest.mark.parametrize(
    ("changes", "warned"),
    [
        ({}, False),
        ({"HOST": "::1"}, False),
        ({"HOST": ANYWHERE}, True),
        ({"HOST": "192.168.1.5"}, True),
        ({"HOST": ANYWHERE, "PUBLIC_URL": "https://bills.lan"}, False),
        ({"HOST": ANYWHERE, "PUBLISHED_LOCALLY": "true"}, False),
        (
            {"HOST": ANYWHERE, "PUBLISHED_LOCALLY": "true", "PUBLIC_URL": "http://bills.lan"},
            True,
        ),
        # Whoever allows another name means to use it from another device.
        ({"HOST": ANYWHERE, "PUBLISHED_LOCALLY": "true", "ALLOWED_HOSTS": OTHER_HOST}, True),
        ({"ALLOWED_HOSTS": OTHER_HOST}, True),
        ({"ALLOWED_HOSTS": OTHER_HOST, "PUBLIC_URL": "https://bills.lan"}, False),
        ({"ALLOWED_HOSTS": '["localhost", "127.0.0.1", "::1"]'}, False),
    ],
)
def test_warning_about_an_unencrypted_way_in(
    home: Home, monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], warned: bool
) -> None:
    for name, value in changes.items():
        monkeypatch.setenv(f"BILL_COLLECTOR_{name}", value)
    # Without a key file the command ends before it listens anywhere.
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(home.folder / "missing"))
    code, text = home.run("serve")
    assert code == 2
    assert ("not encrypted" in text) == warned


def test_first_start_without_a_key_file_says_how_to_make_one(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(home.key))
    code, text = home.run("serve")
    assert code == 2
    assert "missing" in text and "create-key" in text
    assert "reset-credentials" not in text


def test_first_start_with_a_damaged_key_file_only_names_that(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.key.touch(mode=0o600)
    home.key.write_text("damaged")
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", str(home.key))
    code, text = home.run("serve")
    assert code == 2
    assert "malformed" in text and "create-key" not in text


def test_start_with_the_wrong_key_says_what_to_do(with_file: Home) -> None:
    right = read_key_file(with_file.key)
    with_file.key.unlink()
    with_file.run("create-key", "--out", with_file.key)
    code, text = with_file.run("serve")
    assert code == 2
    assert "does not match" in text and "reset-credentials" in text and "rotate-key" in text
    assert with_file.opens_with(right)


def test_a_signal_during_the_start_ends_it_properly(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already while the lock is taken, or the first process of a container would ignore it."""
    reached: list[int] = []

    def folder(data_dir: Path) -> Path:
        signal.raise_signal(signal.SIGTERM)
        raise PermissionError

    monkeypatch.setattr(cli, "private_folder", folder)
    before = signal.signal(signal.SIGTERM, lambda number, frame: reached.append(number))
    try:
        code, text = with_file.run("serve")
    finally:
        signal.signal(signal.SIGTERM, before)
    assert code == 130 and "Interrupted" in text
    assert reached == []


def test_a_database_of_a_newer_version_is_refused(with_file: Home) -> None:
    with closing(sqlite3.connect(with_file.data / "bill-collector.db")) as raw, raw:
        raw.execute("UPDATE alembic_version SET version_num = 'from-the-future'")
    code, text = with_file.run("serve")
    assert code == 2
    assert "newer version" in text


def test_an_upgrade_without_a_copy_is_refused(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    database = with_file.data / "bill-collector.db"
    with closing(sqlite3.connect(database)) as raw, raw:
        # As the version before left it, as far as the start can tell before it copies.
        raw.execute("UPDATE alembic_version SET version_num = '0003'")
    monkeypatch.setattr(backup, "_flush", fail)
    code, text = with_file.run("serve")
    assert code == 2
    assert "copy of it could not be made" in text
    assert "Nothing was changed" in text and "disk space" in text


def test_the_start_names_the_copy_and_partial_ones(home: Home) -> None:
    home.data.mkdir()
    config = Config()
    config.set_main_option("script_location", "bill_collector.storage:migrations")
    database = (home.data / "bill-collector.db").as_posix()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database}")
    command.upgrade(config, "0003")
    partial = home.data / ".bill-collector.before-0003.db.abc123.tmp"
    partial.write_bytes(b"half a copy")

    code, text = home.run("reset-admin", "--yes")

    assert code == 0
    assert str(home.data.resolve() / "bill-collector.before-0003.db") in text
    assert str(partial.resolve()) in text and "delete it" in text
    assert partial.read_bytes() == b"half a copy"


def test_a_damaged_database_is_not_touched(home: Home) -> None:
    home.data.mkdir()
    path = home.data / "bill-collector.db"
    path.write_bytes(b"this is not a database at all" * 100)
    before = path.read_bytes()
    code, text = home.run("serve")
    assert code == 2
    assert "cannot be opened" in text
    assert path.read_bytes() == before


@POSIX_ONLY
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root may write anywhere")
def test_a_data_folder_of_someone_else_is_explained(home: Home) -> None:
    home.data.mkdir()
    home.folder.chmod(0o500)
    try:
        code, text = home.run("create-key", "--out", home.key)
        assert code == 2 and "folder" in text
    finally:
        home.folder.chmod(0o700)


def test_a_key_folder_that_may_not_be_entered_is_explained(
    with_file: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.stat

    def denied(path: Path, *args: Any, **options: Any) -> os.stat_result:
        if path.name == with_file.new.name:
            raise PermissionError
        return real(path, *args, **options)

    before = with_file.key.read_bytes()
    monkeypatch.setattr(Path, "stat", denied)
    code, text = with_file.run("rotate-key", "--new-key-file", with_file.new, "--yes")
    assert code == 2
    assert "Problem with the key" in text and "allowed to enter" in text
    assert with_file.key.read_bytes() == before


@POSIX_ONLY
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root enters anyway")
def test_a_real_closed_key_folder_is_explained(with_file: Home) -> None:
    closed = with_file.folder / "closed"
    closed.mkdir(mode=0o000)
    try:
        code, text = with_file.run("rotate-key", "--new-key-file", closed / "new.key", "--yes")
    finally:
        closed.chmod(0o700)
    assert code == 2
    assert "Problem with the key" in text and "allowed to enter" in text
