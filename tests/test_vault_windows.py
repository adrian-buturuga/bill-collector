"""Rotation with the Windows backend of keyring, which copies an entry before replacing it."""

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bill_collector.config import Settings
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import (
    Vault,
    VaultError,
    check_keychain,
    encode_key,
    generate_key,
    load_or_create_key,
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

    def __init__(self, repo: Repo, settings: Settings, windows: Any) -> None:
        self.repo, self.settings, self.windows = repo, settings, windows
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
    engine = open_database(tmp_path / "data")
    settings = Settings(data_dir=tmp_path / "data", key_file=None)
    yield Installation(Repo(engine), settings, windows)
    engine.dispose()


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
