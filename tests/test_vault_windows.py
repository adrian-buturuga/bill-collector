"""Rotation with the Windows backend of keyring, which copies an entry before replacing it."""

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bill_collector import cli
from bill_collector.config import Settings
from bill_collector.storage.backup import back_up
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import (
    Vault,
    VaultError,
    check_keychain,
    encode_key,
    generate_key,
    load_or_create_key,
    read_key_file,
    rotate_keychain_key,
)

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
VALUE = {"password": "correct-horse-battery"}
USER = "master-key"
# More than the changes that one rotation makes, so that the last cases run undisturbed.
STEPS = range(14)


def clock() -> datetime:
    return NOW


class Crash(BaseException):
    """The process dies here, so no handler of ours may run."""


class Installation:
    """A database that holds a secret, with its key in the Credential Manager."""

    def __init__(self, folder: Path, windows: Any) -> None:
        self.windows = windows
        self.open(folder)
        repo = self.repo
        home = repo.add_household("Home")
        self.account = repo.add_account(home.id, "simulated", "A", {}).id
        self.first = self.load()
        Vault(repo, self.first, clock).store(self.account, "credentials", VALUE)
        stored = repo.get_meta("database-id")
        assert stored is not None
        self.id = stored.decode()
        self.main = f"bill-collector:{self.id}"
        self.main_copy = f"{USER}@{self.main}"
        self.pending = f"bill-collector-pending:{self.id}"
        self.pending_copy = f"{USER}@{self.pending}"

    def open(self, folder: Path) -> None:
        self._engine = open_database(folder)
        self.repo = Repo(self._engine)
        self.settings = Settings(data_dir=folder, key_file=None)

    def close(self) -> None:
        self._engine.dispose()

    def load(self) -> bytes:
        return load_or_create_key(self.settings, self.repo)

    def rotate(self) -> list[str]:
        return rotate_keychain_key(self.settings, self.repo, clock)

    def in_force(self, key: bytes) -> bool:
        try:
            return Vault(self.repo, key, clock).load(self.account, "credentials") == VALUE
        except VaultError:
            return False

    def put(self, target: str, key: bytes) -> None:
        self.windows.entries[target] = (USER, encode_key(key))

    def assert_clean(self, *old: bytes) -> bytes:
        """The next start finds the key, which has its own entry, and no old key is left."""
        key = self.load()
        assert self.in_force(key)
        assert self.windows.entries[self.main] == (USER, encode_key(key))
        for retired in old:
            if retired != key:
                assert self.windows.holding(encode_key(retired)) == set()
        return key


@pytest.fixture
def installed(tmp_path: Path, windows: Any) -> Iterator[Installation]:
    installation = Installation(tmp_path / "data", windows)
    yield installation
    installation.close()


def on_change(number: int, error: BaseException) -> Callable[[str, str], None]:
    """Fail at the given change, counted from 0."""
    changes = iter(range(1000))

    def hook(function: str, target: str) -> None:
        if function != "CredRead" and next(changes) == number:
            raise error

    return hook


def leave_leftovers(installed: Installation) -> list[bytes]:
    """What rotations left behind before this was cleaned up, or when it was cut short."""
    copy, pending, pending_copy = generate_key(), generate_key(), generate_key()
    installed.put(installed.main_copy, copy)
    installed.put(installed.pending, pending)
    installed.put(installed.pending_copy, pending_copy)
    return [copy, pending, pending_copy]


def test_the_backend_really_copies(installed: Installation) -> None:
    """Why the cleaning is needed; if this fails, keyring has changed."""
    import keyring

    keyring.set_password(installed.main, USER, "other")
    assert installed.windows.holding(encode_key(installed.first)) == {installed.main_copy}


def test_rotation_leaves_only_the_new_key(installed: Installation) -> None:
    assert installed.rotate() == []
    assert set(installed.windows.entries) == {installed.main}
    second = installed.assert_clean(installed.first)
    assert installed.rotate() == []
    assert set(installed.windows.entries) == {installed.main}
    installed.assert_clean(installed.first, second)


def test_rotation_removes_what_earlier_ones_left(installed: Installation) -> None:
    leave_leftovers(installed)
    assert installed.rotate() == []
    assert set(installed.windows.entries) == {installed.main}


def test_a_start_removes_what_an_earlier_rotation_left(installed: Installation) -> None:
    old, _, old_pending = leave_leftovers(installed)
    assert installed.load() == installed.first
    assert installed.windows.holding(encode_key(old)) == set()
    assert installed.windows.holding(encode_key(old_pending)) == set()


def test_a_pending_key_is_kept_by_a_start(installed: Installation) -> None:
    """A copy of the data folder may have been cut short with only this key."""
    installed.put(installed.pending, generate_key())
    installed.load()
    assert installed.pending in installed.windows.entries


def test_a_copy_that_is_the_only_key_is_kept(installed: Installation) -> None:
    """keyring also reads the copy, if the entry itself is missing."""
    installed.windows.entries[installed.main_copy] = installed.windows.entries.pop(installed.main)
    assert installed.load() == installed.first
    assert installed.windows.entries.keys() == {installed.main_copy}
    assert installed.rotate() == []
    installed.assert_clean(installed.first)


@pytest.mark.parametrize("leftovers", [False, True])
@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("step", STEPS)
def test_a_kill_at_any_change(
    installed: Installation, step: int, when: str, leftovers: bool
) -> None:
    old = [installed.first, *(leave_leftovers(installed) if leftovers else [])]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, when, on_change(step, Crash()))
        try:
            installed.rotate()
        except Crash:
            assert installed.windows.entries
        else:
            assert step >= 4
    # An unused pending key opens nothing, so only the keys that were used matter.
    used = [old[0], *old[1:2], *old[3:]]
    key = installed.assert_clean(*used)
    assert installed.rotate() == []
    assert set(installed.windows.entries) == {installed.main}
    assert installed.assert_clean(key, *old) != key


@pytest.mark.parametrize("step", STEPS)
def test_a_second_kill_during_the_recovery(installed: Installation, step: int) -> None:
    def killed() -> None:
        raise Crash

    with pytest.MonkeyPatch.context() as patch:
        original = installed.repo.replace_secrets

        def replace(*args: Any) -> None:
            original(*args)
            killed()

        patch.setattr(installed.repo, "replace_secrets", replace)
        with pytest.raises(Crash):
            installed.rotate()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "after", on_change(step, Crash()))
        try:
            installed.load()
        except Crash:
            assert installed.windows.entries
    assert installed.assert_clean(installed.first) != installed.first


@pytest.mark.parametrize("forever", [False, True])
@pytest.mark.parametrize("step", STEPS)
def test_a_failed_change_is_never_hidden(installed: Installation, step: int, forever: bool) -> None:
    """Whatever Windows refuses, the answer says where an old key still is."""
    old = [installed.first, *leave_leftovers(installed)]
    changes = iter(range(1000))

    def refuse(function: str, target: str) -> None:
        if function != "CredRead":
            number = next(changes)
            if number == step or (forever and number > step):
                raise installed.windows.error(5, function)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "before", refuse)
        try:
            remaining = installed.rotate()
        except VaultError as error:
            assert encode_key(installed.first) not in str(error)
        else:
            for key in (old[0], old[1], old[3]):
                assert installed.windows.holding(encode_key(key)) <= set(remaining)
            assert not installed.in_force(installed.first)
        installed.windows.before = lambda function, target: None
    installed.assert_clean(old[0], old[1], old[3])


def test_a_locked_copy_is_reported_and_removed_later(
    installed: Installation, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(function: str, target: str) -> None:
        if function == "CredDelete" and target == installed.main_copy:
            raise installed.windows.error(5, function)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "before", refuse)
        assert installed.rotate() == [installed.main_copy]
        assert installed.windows.holding(encode_key(installed.first)) == {installed.main_copy}
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            key = installed.load()
        [record] = caplog.records
        assert "old key" in record.getMessage()
        assert installed.id not in record.getMessage()
        assert installed.in_force(key)
    assert installed.assert_clean(installed.first) == key


def test_a_copy_that_cannot_be_checked_counts_as_remaining(installed: Installation) -> None:
    def refuse(function: str, target: str) -> None:
        if function == "CredRead" and target == installed.main_copy:
            raise installed.windows.error(5, function)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "before", refuse)
        assert installed.rotate() == [installed.main_copy]
    installed.assert_clean(installed.first)


def test_an_unfinished_switch_says_that_the_old_key_remains(installed: Installation) -> None:
    def refuse(function: str, target: str) -> None:
        if function == "CredWrite" and target == installed.main:
            raise installed.windows.error(5, function)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "before", refuse)
        with pytest.raises(VaultError, match="old key.*still"):
            installed.rotate()
    installed.assert_clean(installed.first)


def test_other_entries_are_never_touched(installed: Installation) -> None:
    others = {
        "bill-collector:other": (USER, "a"),
        f"{USER}@bill-collector:other": (USER, "b"),
        "bill-collector": (USER, "c"),
        "mail": ("someone", "d"),
        # The right name, but written by somebody else.
        installed.pending_copy: ("someone", "e"),
    }
    installed.windows.entries.update(others)
    installed.windows.touched.clear()
    installed.rotate()
    installed.load()
    assert all(target.endswith(installed.id) for target in installed.windows.touched)
    assert others.items() <= installed.windows.entries.items()


def test_first_use_and_a_reset_make_no_copies(installed: Installation) -> None:
    assert set(installed.windows.entries) == {installed.main}
    check_keychain()
    installed.repo.reset_secrets()
    Vault(installed.repo, installed.load(), clock)
    # The entry of the old identity stays, for older backups; the new one has no copy.
    assert installed.main in installed.windows.entries
    assert len(installed.windows.entries) == 2
    assert not any("@" in target for target in installed.windows.entries)


# A backup from before a rotation


def cut_short(installed: Installation, how: str) -> None:
    """A rotation after which Windows still has a copy of the old key."""

    def refuse(function: str, target: str) -> None:
        if function == "CredDelete" and "@" in target:
            if how == "killed":
                raise Crash
            raise installed.windows.error(5, function)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(installed.windows, "before", refuse)
        if how == "killed":
            with pytest.raises(Crash):
                installed.rotate()
        else:
            assert installed.rotate() == [installed.main_copy]


@pytest.fixture(params=["refused", "killed"])
def restored(installed: Installation, request: pytest.FixtureRequest) -> Installation:
    """The database from before a rotation, whose key is only in a copy."""
    folder = installed.settings.data_dir
    back_up(folder / "bill-collector.db", folder.parent / "backup.db")
    cut_short(installed, request.param)
    aside = folder.parent / "aside"
    installed.close()
    folder.rename(aside)
    folder.mkdir()
    (folder.parent / "backup.db").rename(folder / "bill-collector.db")
    installed.open(folder)
    return installed


def test_a_restored_backup_finds_its_key_in_the_copy(
    restored: Installation, caplog: pytest.LogCaptureFixture
) -> None:
    before = dict(restored.windows.entries)
    for _ in range(2):  # and also at every later start
        caplog.clear()
        assert restored.load() == restored.first
        assert restored.in_force(restored.first)
        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert "rotate-key --new-key-file" in record.getMessage()
        assert "starting the newer database deletes" in record.getMessage()
        assert restored.id not in record.getMessage()
    # The newer key is still needed by the database that was moved aside.
    assert restored.windows.entries == before


def test_the_database_that_was_moved_aside_still_opens(restored: Installation) -> None:
    restored.load()
    restored.close()
    restored.open(restored.settings.data_dir.parent / "aside")
    assert restored.assert_clean(restored.first) != restored.first


def test_a_copy_of_the_pending_entry_is_found_too(restored: Installation) -> None:
    entries = restored.windows.entries
    entries[restored.pending_copy] = entries.pop(restored.main_copy)
    before = dict(entries)
    # Windows answers with this copy when asked for the pending entry, which must not be taken
    # for an unfinished rotation: finishing it would replace the newer key.
    assert restored.load() == restored.first
    assert entries == before
    with pytest.raises(VaultError, match="--new-key-file"):
        restored.rotate()
    assert entries == before


def test_a_copy_is_never_replaced_by_another_rotation(restored: Installation) -> None:
    """Each write to the keychain would push one of the two keys out."""
    before = dict(restored.windows.entries)
    with pytest.raises(VaultError, match="--new-key-file"):
        restored.rotate()
    assert restored.windows.entries == before
    assert restored.in_force(restored.first)


def test_the_way_out_keeps_every_password(
    restored: Installation, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = dict(restored.windows.entries)
    restored.close()
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", str(restored.settings.data_dir))
    assert cli.main(["rotate-key", "--yes"]) == 2
    text = capsys.readouterr().err
    assert "--new-key-file" in text and "reset-credentials" not in text

    new = restored.settings.data_dir.parent / "new.key"
    assert cli.main(["rotate-key", "--new-key-file", str(new), "--yes"]) == 0
    # The start of the newer database deletes it.
    assert "old key stays" not in capsys.readouterr().out
    restored.open(restored.settings.data_dir)
    assert restored.in_force(read_key_file(new))
    assert restored.windows.entries == before


def test_a_keychain_that_cannot_be_read_is_no_reason_for_a_reset(
    restored: Installation, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(function: str, target: str) -> None:
        if target == restored.main_copy:
            raise restored.windows.error(5, function)

    restored.close()
    monkeypatch.setattr(restored.windows, "before", refuse)
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", str(restored.settings.data_dir))
    assert cli.main(["rotate-key", "--yes"]) == 2
    text = capsys.readouterr().err
    assert "cannot use the system keychain" in text and "Nothing was changed" in text
    assert "reset-credentials" not in text


def test_without_any_matching_key_the_reset_is_offered(
    installed: Installation, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.windows.entries.clear()
    installed.put(installed.main_copy, generate_key())
    installed.close()
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", str(installed.settings.data_dir))
    assert cli.main(["rotate-key", "--yes"]) == 2
    text = capsys.readouterr().err
    assert "no key that matches" in text and "reset-credentials" in text
