import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bill_collector.attempts import Attempts, NotCountedError
from bill_collector.storage.repo import Repo, open_database

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


class World:
    """A database that outlives the processes that count in it."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.now = NOW
        self.engine = open_database(folder)
        repo = Repo(self.engine)
        home = repo.add_household("Home")
        self.account = repo.add_account(home.id, "simulated", "Main").id
        self.other = repo.add_account(home.id, "simulated", "Other").id

    def start(self) -> Attempts:
        """The count of a process that has just started."""
        self.engine.dispose()
        self.engine = open_database(self.folder)
        return Attempts(lambda: self.now, Repo(self.engine))

    def query(self, sql: str) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(self.folder / "bill-collector.db")) as raw, raw:
            return raw.execute(sql).fetchall()

    def refuse(self, what: str) -> None:
        """Make the database fail every write of this kind to the count."""
        self.query(
            f"CREATE TRIGGER no_{what} BEFORE {what} ON login_attempt "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path / "data")
    yield world
    world.engine.dispose()


def test_a_clock_that_was_ahead_does_not_block_for_longer(world: World) -> None:
    world.now = NOW + timedelta(hours=5)
    attempts = world.start()
    for _ in range(3):
        attempts.add(world.account)
    world.now = NOW
    limit = attempts.limit(world.account)
    # They still count, but only as if they had just been made.
    assert limit is not None and limit.until == NOW + timedelta(minutes=15)
    world.now = NOW + timedelta(minutes=15)
    assert attempts.limit(world.account) is None


def test_the_ninth_of_a_day_is_refused_after_a_restart(world: World) -> None:
    attempts = world.start()
    for _ in range(8):
        attempts.add(world.account)
        world.now += timedelta(hours=1)
    limit = world.start().limit(world.account)
    assert limit is not None and limit.text == "connect.limit_day"
    assert limit.until == NOW + timedelta(hours=24)
    assert world.start().limit(world.other) is None


def test_the_fourth_in_a_quarter_hour_is_refused_after_a_restart(world: World) -> None:
    attempts = world.start()
    for _ in range(3):
        attempts.add(world.account)
    limit = world.start().limit(world.account)
    assert limit is not None and limit.until == NOW + timedelta(minutes=15)


def made(world: World, at: datetime, count: int = 8) -> None:
    """Attempts of a process whose clock shows ``at``."""
    world.now = at
    attempts = world.start()
    for _ in range(count):
        attempts.add(world.account)


def until(world: World, at: datetime) -> datetime | None:
    """A look by a new process whose clock shows ``at``: until when it has to wait."""
    world.now = at
    limit = world.start().limit(world.account)
    return None if limit is None else limit.until


SECOND = timedelta(seconds=1)
DAY = timedelta(hours=24)


@pytest.mark.parametrize(
    ("wrong", "count", "wait"),
    [
        # A computer without a clock battery starts like that.
        (datetime(1970, 1, 1, tzinfo=UTC), 8, DAY),
        (NOW - timedelta(minutes=40), 3, timedelta(minutes=15)),
    ],
)
def test_a_clock_that_was_behind_for_a_while_erases_nothing(
    world: World, wrong: datetime, count: int, wait: timedelta
) -> None:
    made(world, NOW, count)
    assert until(world, wrong) is not None
    assert until(world, NOW + timedelta(minutes=1)) == NOW + wait


def test_a_clock_set_back_for_good_neither_frees_nor_blocks_for_longer_than_a_day(
    world: World,
) -> None:
    made(world, NOW)
    back = NOW - timedelta(days=30)
    assert until(world, back) == back + DAY
    assert until(world, back + DAY - SECOND) == back + DAY
    assert until(world, back + DAY) is None


def test_a_clock_that_was_years_ahead_does_not_block_for_longer_than_a_day(world: World) -> None:
    made(world, NOW + timedelta(days=5 * 365))
    assert until(world, NOW) == NOW + DAY
    assert until(world, NOW + DAY - SECOND) == NOW + DAY
    assert until(world, NOW + DAY) is None


def test_a_clock_that_was_hours_ahead_frees_never_early_and_at_the_latest_a_day_after_it(
    world: World,
) -> None:
    ahead = timedelta(hours=10)
    made(world, NOW + ahead)
    assert until(world, NOW) == NOW + DAY
    assert until(world, NOW + DAY - SECOND) is not None
    assert until(world, NOW + ahead + DAY - SECOND) == NOW + ahead + DAY
    assert until(world, NOW + ahead + DAY) is None


def test_a_note_about_a_wrong_clock_goes_once_the_time_is_no_longer_ahead(world: World) -> None:
    made(world, NOW + timedelta(hours=5), 3)
    assert until(world, NOW) is not None
    until(world, NOW + timedelta(hours=5))
    assert world.query("SELECT DISTINCT seen_ahead_at FROM login_attempt") == [(None,)]
    # Set back once more, they count from now and not from the first time it happened.
    again = NOW + timedelta(hours=1)
    assert until(world, again) == again + timedelta(minutes=15)


def test_attempts_are_limited_in_the_order_of_their_times(world: World) -> None:
    ahead = NOW + timedelta(hours=10)
    made(world, ahead, 2)
    assert until(world, NOW) is None
    made(world, ahead - timedelta(minutes=1), 1)
    # The one made last is the earliest once the others count from their own times again.
    assert until(world, ahead) == ahead + timedelta(minutes=14)


def test_a_count_that_cannot_be_corrected_is_still_applied(world: World) -> None:
    attempts = world.start()
    for _ in range(3):
        attempts.add(world.account)
    world.refuse("UPDATE")
    world.now = NOW - timedelta(hours=1)
    limit = attempts.limit(world.account)
    assert limit is not None and limit.until == world.now + timedelta(minutes=15)


def test_adding_deletes_the_old_attempts_of_that_account_only(world: World) -> None:
    attempts = world.start()
    attempts.add(world.account)
    attempts.add(world.other)
    # As a clock that is wrong by more than a day would have it.
    world.now = NOW + timedelta(hours=24)
    attempts.add(world.account)
    rows = world.query("SELECT account_id, count(*) FROM login_attempt GROUP BY account_id")
    assert set(rows) == {(world.account, 1), (world.other, 1)}
    assert world.query("SELECT count(*) FROM login_attempt WHERE at < '2026-12-24'") == [(1,)]


def test_failures_survive_a_restart_and_a_success_clears_them(world: World) -> None:
    attempts = world.start()
    for _ in range(2):
        attempts.add(world.account)
        attempts.fail(world.account)
    attempts = world.start()
    assert attempts.is_risky(world.account)
    attempts.add(world.account)
    attempts.succeed(world.account)
    assert not world.start().is_risky(world.account)


def test_only_the_latest_attempt_fails(world: World) -> None:
    attempts = world.start()
    attempts.add(world.account)
    attempts.add(world.account)
    attempts.add(world.other)
    attempts.fail(world.account)
    assert world.query("SELECT failed FROM login_attempt ORDER BY id") == [(0,), (1,), (0,)]


def test_a_forgotten_account_has_no_attempts(world: World) -> None:
    attempts = world.start()
    for account in (world.account, world.other):
        for _ in range(3):
            attempts.add(account)
    attempts.forget(world.account)
    assert world.start().limit(world.account) is None
    assert world.start().limit(world.other) is not None


def test_an_attempt_that_cannot_be_written_down_is_refused(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    attempts = world.start()
    world.refuse("INSERT")
    with pytest.raises(NotCountedError):
        attempts.add(world.account)
    assert world.query("SELECT count(*) FROM login_attempt") == [(0,)]
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_how_an_attempt_went_may_fail_to_be_written(world: World) -> None:
    """It is counted already, and what the provider answered must not get lost."""
    attempts = world.start()
    attempts.add(world.account)
    world.refuse("UPDATE")
    attempts.fail(world.account)
    attempts.succeed(world.account)
