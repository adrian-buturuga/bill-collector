import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from bill_collector.attempts import Attempts
from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Field,
    Manifest,
    Reply,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.registry import Registry
from bill_collector.domain.bills import LocationFacts
from bill_collector.runner import Refresh, Runner
from bill_collector.scheduler import Scheduler, can_check_now, next_action, slot_for
from bill_collector.storage.repo import (
    Account,
    AccountState,
    CheckRun,
    Repo,
    RunOutcome,
    open_database,
)
from bill_collector.vault import Vault

LOCAL = ZoneInfo("Europe/Bucharest")
WINDOW = (time(6), time(9))
# 14:00 in Bucharest, after the whole window.
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
SLOT = slot_for("account", date(2026, 12, 23), *WINDOW)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
HOME = Snapshot(locations=(LocationFacts("home", "Home", ()),), complete=True)


def account(state: AccountState = AccountState.OK, signed_in: datetime | None = None) -> Account:
    return Account("account", "short", "household", "scripted", "Label", state, signed_in)


def run(
    started: datetime,
    outcome: RunOutcome = RunOutcome.OK,
    category: ErrorCategory | None = None,
    took: timedelta = timedelta(),
) -> CheckRun:
    finished = None if outcome is RunOutcome.RUNNING else started + took
    return CheckRun("run", "account", started, finished, outcome, category, 0)


def decide(
    runs: list[CheckRun],
    now: datetime,
    *,
    state: AccountState = AccountState.OK,
    keep_alive: timedelta | None = None,
    saved: datetime | None = None,
    kept: datetime | None = None,
    answer: tuple[datetime, Refresh | ErrorCategory] | None = None,
    signed_in: datetime | None = None,
    refused: bool = False,
) -> str | None:
    return next_action(
        account(state, signed_in),
        runs,
        now,
        window=WINDOW,
        keep_alive=keep_alive,
        last_session_save=saved,
        last_keep_alive=kept,
        last_answer=answer,
        session_refused=refused,
    )


# Slots


def test_a_slot_is_stable_whole_seconds_inside_the_window() -> None:
    day = date(2026, 12, 23)
    for name in ("a", "b", "c", "d"):
        slot = slot_for(name, day, *WINDOW)
        assert slot == slot_for(name, day, *WINDOW)
        assert slot.utcoffset() == timedelta()
        assert slot.microsecond == 0
        assert WINDOW[0] <= slot.astimezone(LOCAL).time() < WINDOW[1]


def test_slots_are_spread_over_the_window() -> None:
    hours = {
        slot_for(f"account-{n}", date(2026, 12, 23), *WINDOW).astimezone(LOCAL).hour
        for n in range(50)
    }
    assert hours == {6, 7, 8}


@pytest.mark.parametrize("change", [date(2027, 3, 28), date(2027, 10, 31)])
def test_a_slot_keeps_its_local_time_across_clock_changes(change: date) -> None:
    before = slot_for("account", change - DAY, *WINDOW)
    after = slot_for("account", change, *WINDOW)
    assert before.astimezone(LOCAL).time() == after.astimezone(LOCAL).time()
    assert after - before != DAY


@pytest.mark.parametrize("change", [date(2027, 3, 28), date(2027, 10, 31)])
def test_a_missing_or_doubled_local_time_is_one_instant_and_one_check(change: date) -> None:
    # Both clock changes are between 03:00 and 04:00 in Bucharest.
    window = (time(3), time(4))
    slot = slot_for("account", change, *window)
    previous = slot_for("account", change - DAY, *window)
    assert previous < slot < slot_for("account", change + DAY, *window)
    now = previous + MINUTE
    runs = [run(now)]
    checks = []
    while now < slot + 6 * HOUR:
        if next_action(
            account(), runs, now, window=window, keep_alive=None, last_session_save=None
        ):
            checks.append(now)
            runs.insert(0, run(now))
        now += timedelta(minutes=5)
    assert len(checks) == 1


# Daily checks


def test_an_account_without_runs_is_due() -> None:
    assert decide([], NOW) == "check"
    assert decide([], SLOT - HOUR) == "check"


def test_one_check_per_day() -> None:
    runs = [run(SLOT)]
    tomorrow = slot_for("account", date(2026, 12, 24), *WINDOW)
    assert decide(runs, SLOT + MINUTE) is None
    assert decide(runs, tomorrow - timedelta(seconds=1)) is None
    assert decide(runs, tomorrow) == "check"


def test_a_missed_slot_runs_once_even_after_days() -> None:
    old = run(SLOT - 3 * DAY)
    assert decide([old], NOW) == "check"
    assert decide([run(NOW), old], NOW + MINUTE) is None


def test_a_manual_run_before_the_slot_delays_it_but_does_not_replace_it() -> None:
    runs = [run(SLOT - MINUTE)]
    assert decide(runs, SLOT) is None
    assert decide(runs, SLOT + 14 * MINUTE - timedelta(seconds=1)) is None
    assert decide(runs, SLOT + 14 * MINUTE) == "check"


# Distance before the first check of a slot


@pytest.mark.parametrize(
    ("category", "before"),
    [(ErrorCategory.BLOCKED, MINUTE), (ErrorCategory.RATE_LIMITED, timedelta(seconds=30))],
)
def test_a_refusal_just_before_the_slot_delays_it_by_six_hours(
    category: ErrorCategory, before: timedelta
) -> None:
    runs = [run(SLOT - before, RunOutcome.FAILED, category, took=before)]
    due = SLOT + 6 * HOUR
    assert decide(runs, SLOT) is None
    assert decide(runs, due - timedelta(seconds=1)) is None
    # Well past the end of the window, and still run.
    assert due.astimezone(LOCAL).time() > WINDOW[1]
    assert decide(runs, due) == "check"


def test_a_start_just_before_the_slot_after_days_off_keeps_a_gap() -> None:
    runs = [run(SLOT - 3 * DAY)]
    assert decide(runs, SLOT - 5 * MINUTE) == "check"
    runs.insert(0, run(SLOT - 5 * MINUTE))
    assert decide(runs, SLOT) is None
    assert decide(runs, SLOT + 10 * MINUTE) == "check"


def test_a_late_retry_of_yesterday_delays_today_which_keeps_its_retries() -> None:
    down = ErrorCategory.PROVIDER_UNAVAILABLE
    runs = [run(SLOT - 10 * MINUTE, RunOutcome.FAILED, down)]
    assert decide(runs, SLOT) is None
    assert decide(runs, SLOT + 5 * MINUTE) == "check"
    runs.insert(0, run(SLOT + 5 * MINUTE, RunOutcome.FAILED, down))
    assert decide(runs, SLOT + 10 * MINUTE) == "check"


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_a_refused_refresh_before_the_slot_delays_the_check(category: ErrorCategory) -> None:
    refused = SLOT - 10 * MINUTE
    runs = [run(SLOT - DAY)]
    end = refused + 6 * HOUR
    assert decide(runs, SLOT, answer=(refused, category)) is None
    assert decide(runs, end - timedelta(seconds=1), answer=(refused, category)) is None
    assert decide(runs, end, answer=(refused, category)) == "check"


def test_a_retry_waits_out_a_refused_refresh() -> None:
    runs = [run(SLOT, RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE)]
    answer = (SLOT + MINUTE, ErrorCategory.RATE_LIMITED)
    end = SLOT + MINUTE + 6 * HOUR
    assert decide(runs, SLOT + 5 * MINUTE, answer=answer) is None
    assert decide(runs, end - timedelta(seconds=1), answer=answer) is None
    assert decide(runs, end, answer=answer) == "check"


def test_only_a_later_success_lifts_the_distance_from_a_refused_check() -> None:
    refused = run(SLOT - 2 * HOUR, RunOutcome.FAILED, ErrorCategory.BLOCKED)
    soon = SLOT - 30 * MINUTE
    assert decide([refused], soon, keep_alive=HOUR, saved=SLOT - DAY) is None
    lifted = [run(SLOT - HOUR), refused]
    assert decide(lifted, soon, keep_alive=HOUR, saved=SLOT - DAY) == "keep_alive"
    down = ErrorCategory.PROVIDER_UNAVAILABLE
    failed = run(SLOT - HOUR, RunOutcome.FAILED, down)
    # Nor may a retry of that later check come sooner.
    assert (
        decide(
            [failed, run(SLOT - 2 * HOUR, RunOutcome.FAILED, ErrorCategory.BLOCKED)],
            SLOT - 30 * MINUTE,
        )
        is None
    )


# Keep-alive after a refusal


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_no_keep_alive_for_six_hours_after_a_refused_check(category: ErrorCategory) -> None:
    refused = run(SLOT, RunOutcome.FAILED, category, took=MINUTE)
    # Also when the owner has tried since without success.
    runs = [run(SLOT + HOUR, RunOutcome.FAILED, ErrorCategory.ACTION_REQUIRED), refused]
    end = SLOT + MINUTE + 6 * HOUR
    assert decide(runs, end - MINUTE, keep_alive=HOUR, saved=SLOT) is None
    assert decide(runs, end, keep_alive=HOUR, saved=SLOT) == "keep_alive"


# Retries

TEMPORARY = [
    (RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE),
    (RunOutcome.FAILED, None),
    (RunOutcome.INTERRUPTED, None),
]
# An answer that was not understood, or not in full.
NOT_UNDERSTOOD = [(RunOutcome.FAILED, ErrorCategory.FORMAT_CHANGED), (RunOutcome.PARTIAL, None)]


@pytest.mark.parametrize(("outcome", "category"), TEMPORARY)
def test_temporary_failures_retry_three_times(
    outcome: RunOutcome, category: ErrorCategory | None
) -> None:
    runs = [run(SLOT, outcome, category, took=MINUTE)]
    for delay in (5, 15, 45):
        due = runs[0].started_at + MINUTE + timedelta(minutes=delay)
        assert decide(runs, due - timedelta(seconds=1)) is None
        assert decide(runs, due) == "check"
        runs.insert(0, run(due, outcome, category, took=MINUTE))
    assert decide(runs, runs[0].started_at + 10 * HOUR) is None
    assert decide(runs, SLOT + DAY) == "check"


@pytest.mark.parametrize(("outcome", "category"), NOT_UNDERSTOOD)
def test_an_answer_that_was_not_understood_is_repeated_once(
    outcome: RunOutcome, category: ErrorCategory | None
) -> None:
    runs = [run(SLOT, outcome, category, took=MINUTE)]
    due = SLOT + 6 * MINUTE
    assert decide(runs, due - timedelta(seconds=1)) is None
    assert decide(runs, due) == "check"
    runs.insert(0, run(due, outcome, category, took=MINUTE))
    assert decide(runs, due + 10 * HOUR) is None
    assert decide(runs, SLOT + DAY) == "check"


DOWN = (RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE)
UNREADABLE = (RunOutcome.FAILED, ErrorCategory.FORMAT_CHANGED)
PARTLY = (RunOutcome.PARTIAL, None)


@pytest.mark.parametrize(
    ("results", "minutes"),
    [
        # The minutes after the last of the results at which it is repeated, if it is.
        ([DOWN, PARTLY], 5),
        ([DOWN, DOWN, UNREADABLE], 5),
        ([PARTLY, DOWN], 15),
        ([UNREADABLE, DOWN, DOWN], 45),
        ([PARTLY, DOWN, UNREADABLE], None),
        ([UNREADABLE, PARTLY], None),
        ([DOWN, DOWN, DOWN, PARTLY], None),
    ],
)
def test_results_of_both_kinds_in_one_slot(
    results: list[tuple[RunOutcome, ErrorCategory | None]], minutes: int | None
) -> None:
    runs = [run(SLOT + n * HOUR, *result) for n, result in enumerate(results)]
    runs.reverse()
    last = runs[0].started_at
    if minutes is None:
        assert decide(runs, last + 10 * HOUR) is None
    else:
        assert decide(runs, last + minutes * MINUTE - timedelta(seconds=1)) is None
        assert decide(runs, last + minutes * MINUTE) == "check"


@pytest.mark.parametrize(
    "category",
    [
        ErrorCategory.RATE_LIMITED,
        ErrorCategory.BLOCKED,
        ErrorCategory.INVALID_CREDENTIALS,
        ErrorCategory.ACTION_REQUIRED,
    ],
)
def test_other_failures_wait_for_the_next_slot(category: ErrorCategory) -> None:
    runs = [run(SLOT, RunOutcome.FAILED, category)]
    assert decide(runs, SLOT + 10 * HOUR) is None
    assert decide(runs, SLOT + DAY) == "check"


def test_a_run_left_running_counts_as_failed_at_its_start() -> None:
    runs = [run(SLOT, RunOutcome.RUNNING)]
    assert decide(runs, SLOT + 4 * MINUTE) is None
    assert decide(runs, SLOT + 5 * MINUTE) == "check"


@pytest.mark.parametrize("state", [AccountState.INVALID_CREDENTIALS, AccountState.ACTION_REQUIRED])
def test_a_paused_account_is_neither_checked_nor_kept_alive(state: AccountState) -> None:
    saved = NOW - DAY
    assert decide([], NOW, state=state, keep_alive=HOUR, saved=saved) is None
    assert decide([run(NOW)], NOW, state=state, keep_alive=HOUR, saved=saved) is None


# Keep-alive


def test_keep_alive_is_due_after_the_interval() -> None:
    runs = [run(SLOT)]
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - HOUR) == "keep_alive"
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - 59 * MINUTE) is None
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - DAY, kept=NOW - MINUTE) is None
    assert decide(runs, NOW, keep_alive=HOUR, saved=None) is None
    assert decide(runs, NOW, keep_alive=None, saved=NOW - DAY) is None


def test_a_check_wins_over_keep_alive() -> None:
    assert decide([], NOW, keep_alive=HOUR, saved=NOW - DAY) == "check"


# Cooldown


def test_check_now_waits_fifteen_minutes_from_the_last_start() -> None:
    runs = [run(NOW, took=10 * MINUTE), run(NOW - DAY)]
    assert not can_check_now(runs, NOW + 14 * MINUTE)
    assert can_check_now(runs, NOW + 15 * MINUTE)
    assert can_check_now([], NOW)


@pytest.mark.parametrize("runs", [[], [run(SLOT - DAY)]], ids=["new", "daily"])
def test_a_guided_sign_in_keeps_checks_away_for_fifteen_minutes(runs: list[CheckRun]) -> None:
    signed_in = SLOT - MINUTE
    end = signed_in + 15 * MINUTE
    assert decide(runs, SLOT, signed_in=signed_in) is None
    assert decide(runs, end - timedelta(seconds=1), signed_in=signed_in) is None
    assert decide(runs, end, signed_in=signed_in) == "check"
    assert not can_check_now(runs, end - timedelta(seconds=1), signed_in)
    assert can_check_now(runs, end, signed_in)


def test_a_guided_sign_in_also_delays_a_retry() -> None:
    runs = [run(SLOT, RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE)]
    signed_in = SLOT + 4 * MINUTE
    assert decide(runs, SLOT + 5 * MINUTE, signed_in=signed_in) is None
    assert decide(runs, SLOT + 19 * MINUTE, signed_in=signed_in) == "check"


def test_a_sign_in_from_a_wrong_clock_does_not_stop_the_checks() -> None:
    signed_in = SLOT + 400 * DAY
    assert decide([], SLOT, signed_in=signed_in) == "check"
    assert can_check_now([], SLOT, signed_in)


# A clock that jumps


def test_a_small_step_back_causes_no_extra_check() -> None:
    runs = [run(SLOT)]
    assert decide(runs, SLOT - HOUR) is None
    assert decide(runs, SLOT) is None
    assert not can_check_now(runs, SLOT - HOUR)


def test_runs_far_in_the_future_do_not_stop_checks() -> None:
    runs = [run(NOW + 365 * DAY, RunOutcome.FAILED, ErrorCategory.BLOCKED)]
    assert decide(runs, NOW) == "check"
    assert can_check_now(runs, NOW)
    assert decide([*runs, run(NOW)], NOW + MINUTE) is None


def test_a_session_saved_far_in_the_future_is_still_kept_alive() -> None:
    runs = [run(SLOT)]
    ahead = NOW + 365 * DAY
    assert decide(runs, NOW, keep_alive=HOUR, saved=ahead) == "keep_alive"
    assert decide(runs, NOW, keep_alive=HOUR, saved=ahead, kept=NOW) is None


# A finish time from a wrong clock


@pytest.mark.parametrize("took", [365 * DAY, -365 * DAY, HOUR + MINUTE])
def test_an_implausible_finish_time_is_not_trusted(took: timedelta) -> None:
    blocked = run(SLOT - 10 * MINUTE, RunOutcome.FAILED, ErrorCategory.BLOCKED, took=took)
    end = blocked.started_at + 6 * HOUR
    assert decide([blocked], end - MINUTE) is None
    assert decide([blocked], end) == "check"
    assert decide([blocked], end - MINUTE, keep_alive=HOUR, saved=SLOT - DAY) is None
    down = run(SLOT, RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE, took=took)
    assert decide([down], SLOT + 4 * MINUTE) is None
    assert decide([down], SLOT + 5 * MINUTE) == "check"


def test_a_check_of_up_to_an_hour_counts_from_its_finish() -> None:
    down = run(SLOT, RunOutcome.FAILED, ErrorCategory.PROVIDER_UNAVAILABLE, took=HOUR)
    assert decide([down], SLOT + HOUR + 4 * MINUTE) is None
    assert decide([down], SLOT + HOUR + 5 * MINUTE) == "check"


def test_an_answer_dated_far_ahead_is_ignored() -> None:
    runs = [run(SLOT)]
    far = (NOW + 365 * DAY, ErrorCategory.BLOCKED)
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - DAY, answer=far) == "keep_alive"
    near = (NOW + HOUR, ErrorCategory.BLOCKED)
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - DAY, answer=near) is None


def test_a_refused_session_is_not_sent_again() -> None:
    runs = [run(SLOT)]
    assert decide(runs, NOW, keep_alive=HOUR, saved=NOW - DAY, refused=True) is None


# The loop


class FakeTime:
    """A wall clock that can be moved, and a sleep that only time moved by the test ends."""

    def __init__(self) -> None:
        self.now = NOW
        self.elapsed = 0.0
        self.sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def clock(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.elapsed + seconds, future))
        await future

    async def advance(self, seconds: float) -> None:
        self.elapsed += seconds
        self.now += timedelta(seconds=seconds)
        for due, future in self.sleepers:
            if due <= self.elapsed and not future.done():
                future.set_result(None)
        await settle()


async def settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


class Scripted:
    """What each fetch does is chosen by the token in the session of the account."""

    def __init__(self) -> None:
        self.manifest = Manifest(
            id="scripted",
            name="Scripted",
            hosts=frozenset({"scripted.invalid"}),
            fields=(Field("username", "connector.simulated.username", secret=False),),
            interactive_login=False,
        )
        self.fetched: list[str] = []
        self.logins: list[str] = []
        self.refreshed: list[str] = []
        self.failing: set[str] = set()
        self.category = ErrorCategory.PROVIDER_UNAVAILABLE
        self.expired: set[str] = set()
        self.refreshing: asyncio.Event | None = None
        self.held: dict[str, asyncio.Event] = {}
        self.cancelled: list[str] = []
        self.running = 0
        self.most = 0

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        name = str(credentials["username"])
        self.logins.append(name)
        if name in self.failing:
            raise ConnectorError(self.category, "network_error")
        return {"token": name}

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session:
        raise AssertionError("nobody answers")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        name = str(session["token"])
        self.refreshed.append(name)
        if name in self.expired:
            raise SessionExpired
        if name in self.failing:
            raise ConnectorError(self.category, "network_error")
        if self.refreshing is not None:
            await self.refreshing.wait()
            return {"token": f"new-{name}"}
        return session

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        name = str(session["token"])
        self.fetched.append(name)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if name in self.held:
                await self.held[name].wait()
        except asyncio.CancelledError:
            self.cancelled.append(name)
            raise
        finally:
            self.running -= 1
        if name in self.failing:
            raise ConnectorError(self.category, "network_error")
        return HOME


class KeepingAlive(Scripted):
    def __init__(self) -> None:
        super().__init__()
        self.manifest = replace(self.manifest, id="keeping", keep_alive=timedelta(minutes=20))


class Connectors(Registry):
    def __init__(self, *connectors: Connector) -> None:
        super().__init__(enable_simulated=False, providers=())
        self._connectors = {connector.manifest.id: connector for connector in connectors}


class FlakyRepo(Repo):
    """Fails the named reads, as a locked or damaged database would."""

    def __init__(self, engine: Engine) -> None:
        super().__init__(engine)
        self.no_accounts = False
        self.no_runs: set[str] = set()

    def list_accounts(self) -> list[Account]:
        if self.no_accounts:
            raise OperationalError("select", {}, Exception("locked"))
        return super().list_accounts()

    def list_runs(self, account_id: str, limit: int) -> list[CheckRun]:
        if account_id in self.no_runs:
            raise OperationalError("select", {}, Exception("locked"))
        return super().list_runs(account_id, limit)


class World:
    def __init__(self, engine: Engine) -> None:
        self.time = FakeTime()
        self.repo = FlakyRepo(engine)
        self.vault = Vault(self.repo, bytes(range(32)), self.time.clock)
        self.scripted = Scripted()
        self.keeping = KeepingAlive()
        registry = self.registry = Connectors(self.scripted, self.keeping)
        self.attempts = Attempts(self.time.clock, self.repo)
        self.runner = Runner(self.repo, self.vault, registry, self.time.clock, self.attempts)
        self.scheduler = Scheduler(
            self.runner,
            self.repo,
            registry,
            self.time.clock,
            window=WINDOW,
            sleep=self.time.sleep,
        )
        self.household = self.repo.add_household("Home").id
        self.stop = asyncio.Event()

    def account(self, name: str, connector: str = "scripted") -> str:
        account_id = self.repo.add_account(self.household, connector, name).id
        self.vault.store(account_id, "session", {"token": name})
        return account_id

    def signed_out(self, name: str) -> str:
        """An account that has to sign in at its next check."""
        account_id = self.repo.add_account(self.household, "scripted", name).id
        self.vault.store(account_id, "credentials", {"username": name})
        return account_id

    def hold(self, name: str) -> asyncio.Event:
        return self.scripted.held.setdefault(name, asyncio.Event())

    def runs(self, account_id: str) -> list[CheckRun]:
        return self.repo.list_runs(account_id, 100)

    async def start(self) -> asyncio.Task[None]:
        task = asyncio.create_task(self.scheduler.run(self.stop))
        await settle()
        return task

    async def finish(self, task: asyncio.Task[None]) -> None:
        self.stop.set()
        await settle()
        await self.time.advance(10)
        await asyncio.wait_for(task, 5)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    engine = open_database(tmp_path / "data")
    yield World(engine)
    engine.dispose()


def play(world: World, script: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(script())


def test_the_loop_checks_once_and_again_the_next_day(world: World) -> None:
    first = world.account("first")

    async def script() -> None:
        task = await world.start()
        assert world.scripted.fetched == ["first"]
        await world.time.advance(30)
        await world.time.advance(HOUR.total_seconds())
        assert world.scripted.fetched == ["first"]
        await world.time.advance(DAY.total_seconds())
        assert world.scripted.fetched == ["first", "first"]
        await world.finish(task)

    play(world, script)
    assert [item.outcome for item in world.runs(first)] == [RunOutcome.OK, RunOutcome.OK]


def test_the_loop_stops_retrying_after_four_attempts(world: World) -> None:
    world.account("first")
    world.scripted.failing.add("first")

    async def script() -> None:
        task = await world.start()
        for _ in range(3 * 120):
            await world.time.advance(30)
        assert len(world.scripted.fetched) == 4
        await world.finish(task)

    play(world, script)


def test_the_next_check_is_announced_as_it_is_repeated(world: World) -> None:
    account_id = world.account("first")
    today = slot_for(account_id, date(2026, 12, 24), *WINDOW)
    tomorrow = slot_for(account_id, date(2026, 12, 25), *WINDOW)
    world.time.now = today
    record(world, account_id, today, outcome=RunOutcome.PARTIAL)
    assert world.scheduler.next_check(account_id) == today + 5 * MINUTE
    record(world, account_id, today + 5 * MINUTE, outcome=RunOutcome.PARTIAL)
    world.time.now = today + 6 * MINUTE
    assert world.scheduler.next_check(account_id) == tomorrow


def test_it_looks_every_thirty_seconds(world: World) -> None:
    async def script() -> None:
        task = await world.start()
        world.account("late")
        await world.time.advance(29)
        assert world.scripted.fetched == []
        await world.time.advance(1)
        assert world.scripted.fetched == ["late"]
        await world.finish(task)

    play(world, script)


def test_at_most_three_run_at_once_and_a_slow_one_delays_nobody(world: World) -> None:
    for name in ("a", "b", "c", "d", "e"):
        world.account(name)

    async def script() -> None:
        first, second, third = world.hold("a"), world.hold("b"), world.hold("c")
        task = await world.start()
        await world.time.advance(30)
        assert world.scripted.fetched == ["a", "b", "c"]
        second.set()
        await settle()
        # One place is free, taken in turn while the slow two hold theirs.
        await world.time.advance(30)
        assert world.scripted.fetched == ["a", "b", "c", "d"]
        await world.time.advance(30)
        await world.time.advance(30)
        assert world.scripted.fetched == ["a", "b", "c", "d", "e"]
        first.set()
        third.set()
        await world.finish(task)

    play(world, script)
    assert world.scripted.most == 3


def test_accounts_that_stay_due_do_not_starve_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = {world.account(name): name for name in ("a", "b", "c", "d", "e")}
    start_run = world.repo.start_run

    def unrecordable(account_id: str, now: datetime) -> str:
        # No run is stored, so these are due again at every look.
        if ids[account_id] in {"a", "b", "c"}:
            raise OperationalError("insert", {}, Exception("disk full"))
        return start_run(account_id, now)

    async def script() -> None:
        task = await world.start()
        # By now a, b and c may be tried again, and they sort first.
        await world.time.advance(300)
        assert world.scripted.fetched == ["d", "e"]
        await world.finish(task)

    monkeypatch.setattr(world.repo, "start_run", unrecordable)
    play(world, script)


def test_a_failing_keep_alive_is_tried_once_per_interval(world: World) -> None:
    account_id = world.account("kept", "keeping")

    async def script() -> None:
        await world.runner.check(account_id)
        world.keeping.failing.add("kept")
        world.keeping.category = ErrorCategory.FORMAT_CHANGED
        task = await world.start()
        # Due after 20 minutes, and then not again until 40.
        for _ in range(70):
            await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"]
        assert len(world.runs(account_id)) == 1
        await world.finish(task)

    play(world, script)


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_a_refused_refresh_is_not_repeated_for_six_hours(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.account("kept", "keeping")

    async def script() -> None:
        await world.runner.check(account_id)
        world.keeping.failing.add("kept")
        world.keeping.category = category
        task = await world.start()
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept"]
        world.keeping.failing.clear()
        await world.time.advance(6 * 3600 - 30)
        assert world.keeping.refreshed == ["kept"]
        await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"] * 2
        # And from then on at the normal interval.
        await world.time.advance(19 * 60)
        assert world.keeping.refreshed == ["kept"] * 2
        await world.time.advance(60)
        assert world.keeping.refreshed == ["kept"] * 3
        await world.finish(task)

    play(world, script)


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_a_refused_check_stops_keep_alives_for_six_hours(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.account("kept", "keeping")
    world.keeping.failing.add("kept")
    world.keeping.category = category

    async def script() -> None:
        await world.runner.check(account_id)
        world.keeping.failing.clear()
        task = await world.start()
        await world.time.advance(6 * 3600 - 30)
        assert world.keeping.refreshed == []
        await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"]
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept"] * 2
        await world.finish(task)

    play(world, script)


def test_the_loop_delays_the_daily_check_after_a_blocked_refresh(world: World) -> None:
    account_id = world.account("kept", "keeping")
    slot = slot_for(account_id, date(2026, 12, 24), *WINDOW)

    async def until(moment: datetime) -> None:
        await world.time.advance((moment - world.time.now).total_seconds())

    async def script() -> None:
        await world.runner.check(account_id)
        task = await world.start()
        await until(slot - 30 * MINUTE)
        world.keeping.failing.add("kept")
        world.keeping.category = ErrorCategory.BLOCKED
        await until(slot - 10 * MINUTE)
        world.keeping.failing.clear()
        await until(slot)
        await until(slot - 10 * MINUTE + 6 * HOUR - timedelta(seconds=30))
        assert world.keeping.fetched == ["kept"]
        await until(slot - 10 * MINUTE + 6 * HOUR)
        assert world.keeping.fetched == ["kept", "kept"]
        await world.finish(task)

    play(world, script)


def test_a_refusal_is_not_crowded_out_by_later_checks(world: World) -> None:
    account_id = world.account("kept", "keeping")

    def record(started: datetime, category: ErrorCategory | None) -> None:
        outcome = RunOutcome.FAILED if category else RunOutcome.OK
        run_id = world.repo.start_run(account_id, started)
        world.repo.finish_run(run_id, outcome, category, 0, started)

    record(NOW - 5 * HOUR, ErrorCategory.BLOCKED)
    for number in range(19):
        down = ErrorCategory.PROVIDER_UNAVAILABLE
        record(NOW - 5 * HOUR + (number + 1) * 15 * MINUTE, down)
    world.vault.store(account_id, "session", {"token": "kept"})

    async def script() -> None:
        task = await world.start()
        await world.time.advance(30 * 60)
        assert world.keeping.refreshed == []
        await world.time.advance(30 * 60)
        assert world.keeping.refreshed == ["kept"]
        await world.finish(task)

    play(world, script)


def test_a_session_that_was_not_refreshed_waits_for_a_newer_one(world: World) -> None:
    account_id = world.account("kept", "keeping")

    async def script() -> None:
        await world.runner.check(account_id)
        world.keeping.expired.add("kept")
        task = await world.start()
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept"]
        await world.time.advance(8 * 3600)
        await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"]
        world.vault.store(account_id, "session", {"token": "signed-in-again"})
        await world.time.advance(19 * 60)
        assert world.keeping.refreshed == ["kept"]
        await world.time.advance(60)
        assert world.keeping.refreshed == ["kept", "signed-in-again"]
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept", "signed-in-again", "signed-in-again"]
        await world.finish(task)

    play(world, script)


def test_after_an_error_nothing_automatic_starts_for_five_minutes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = world.account("first")
    attempts: list[datetime] = []

    def broken(account_id: str, now: datetime) -> str:
        attempts.append(now)
        raise OperationalError("insert", {}, Exception("disk full"))

    async def script() -> None:
        task = await world.start()
        for _ in range(9):
            await world.time.advance(30)
        assert attempts == [NOW]
        await world.time.advance(30)
        assert attempts == [NOW, NOW + 5 * MINUTE]
        # The owner asking is not held back.
        assert world.scheduler.check_now(account_id)
        await settle()
        assert len(attempts) == 3
        await world.finish(task)

    monkeypatch.setattr(world.repo, "start_run", broken)
    play(world, script)


def test_unknown_connectors_and_database_errors_do_not_stop_the_loop(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.account("gone", "removed")
    broken = world.account("broken")
    world.account("fine")
    world.repo.no_runs.add(broken)
    world.repo.no_accounts = True

    async def script() -> None:
        task = await world.start()
        assert world.scripted.fetched == []
        world.repo.no_accounts = False
        await world.time.advance(30)
        assert world.scripted.fetched == ["fine"]
        world.repo.no_runs.clear()
        await world.time.advance(300)
        assert world.scripted.fetched == ["fine", "broken"]
        await world.finish(task)

    with caplog.at_level(logging.INFO):
        play(world, script)
    assert "could not list the accounts" in caplog.text


def test_an_error_from_the_runner_is_logged_and_the_loop_goes_on(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.account("first")

    def broken(account_id: str, now: datetime) -> str:
        raise OperationalError("insert", {}, Exception("disk full"))

    async def script() -> None:
        task = await world.start()
        assert world.scripted.fetched == []
        monkeypatch.undo()
        await world.time.advance(300)
        assert world.scripted.fetched == ["first"]
        await world.finish(task)

    monkeypatch.setattr(world.repo, "start_run", broken)
    play(world, script)
    assert "a scheduled operation failed" in caplog.text


def test_a_run_that_could_not_be_closed_is_retried_as_a_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.account("first")

    def broken(*args: object, **kwargs: object) -> None:
        raise OperationalError("update", {}, Exception("disk full"))

    async def script() -> None:
        task = await world.start()
        for _ in range(3 * 120):
            await world.time.advance(30)
        assert len(world.scripted.fetched) == 4
        await world.finish(task)

    monkeypatch.setattr(world.repo, "finish_run", broken)
    play(world, script)


def test_many_runs_ahead_of_the_clock_do_not_cause_repeated_checks(world: World) -> None:
    account_id = world.account("first")
    for minute in range(40):
        world.repo.start_run(account_id, NOW + 365 * DAY + minute * MINUTE)

    async def script() -> None:
        task = await world.start()
        for _ in range(10):
            await world.time.advance(30)
        assert world.scripted.fetched == ["first"]
        assert not world.scheduler.check_now(account_id)
        await world.finish(task)

    play(world, script)


def test_a_clock_that_jumps_during_a_blocked_check_does_not_stop_the_checks(
    world: World,
) -> None:
    account_id = world.account("first")
    world.scripted.failing.add("first")
    world.scripted.category = ErrorCategory.BLOCKED

    async def script() -> None:
        held = world.hold("first")
        task = await world.start()
        world.time.now += 365 * DAY
        held.set()
        await settle()
        world.time.now -= 365 * DAY
        world.scripted.failing.clear()
        await world.time.advance(DAY.total_seconds())
        assert world.scripted.fetched == ["first", "first"]
        await world.finish(task)

    play(world, script)
    assert [item.outcome for item in world.runs(account_id)] == [RunOutcome.OK, RunOutcome.FAILED]


def test_an_error_while_looking_is_not_repeated_for_five_minutes(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    broken = world.account("broken")
    world.repo.no_runs.add(broken)

    def reports() -> int:
        return caplog.messages.count("could not tell what is due")

    async def script() -> None:
        task = await world.start()
        for _ in range(9):
            await world.time.advance(30)
        assert reports() == 1
        await world.time.advance(30)
        assert reports() == 2
        await world.finish(task)

    play(world, script)


# Check now


def test_check_now_honours_the_cooldown(world: World) -> None:
    account_id = world.account("first")

    async def script() -> None:
        held = world.hold("first")
        assert world.scheduler.check_now(account_id)
        # Already running, though no run is on record yet.
        assert not world.scheduler.check_now(account_id)
        await settle()
        held.set()
        await settle()
        await world.time.advance(14 * 60)
        assert not world.scheduler.check_now(account_id)
        await world.time.advance(60)
        assert world.scheduler.check_now(account_id)
        await settle()

    play(world, script)
    assert world.scripted.fetched == ["first", "first"]


def record(
    world: World,
    account_id: str,
    started: datetime,
    category: ErrorCategory | None = None,
    outcome: RunOutcome | None = None,
) -> None:
    run_id = world.repo.start_run(account_id, started)
    outcome = outcome or (RunOutcome.FAILED if category else RunOutcome.OK)
    world.repo.finish_run(run_id, outcome, category, 0, started)


@pytest.mark.parametrize(
    "category", [ErrorCategory.INVALID_CREDENTIALS, ErrorCategory.ACTION_REQUIRED]
)
def test_a_sign_in_that_was_waited_for_lifts_the_cooldown(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.account("first")

    async def script() -> None:
        record(world, account_id, NOW - MINUTE, category)
        assert not world.scheduler.check_now(account_id)
        assert world.scheduler.check_now(account_id, after_sign_in=True)
        # Only the cooldown is lifted.
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        await settle()
        # That check worked, so another sign-in is no reason for one more.
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        world.repo.set_state(account_id, AccountState.ACTION_REQUIRED)
        await world.time.advance(15 * 60)
        assert not world.scheduler.check_now(account_id, after_sign_in=True)

    play(world, script)
    assert world.scripted.fetched == ["first"]


@pytest.mark.parametrize(
    ("category", "outcome"),
    [
        (None, RunOutcome.OK),
        (None, RunOutcome.PARTIAL),
        (None, RunOutcome.FAILED),
        (None, RunOutcome.INTERRUPTED),
        (ErrorCategory.PROVIDER_UNAVAILABLE, RunOutcome.FAILED),
        (ErrorCategory.FORMAT_CHANGED, RunOutcome.FAILED),
    ],
)
def test_any_other_sign_in_waits_for_the_cooldown(
    world: World, category: ErrorCategory | None, outcome: RunOutcome
) -> None:
    account_id = world.account("first")

    async def script() -> None:
        # An older rejection does not count any more.
        record(world, account_id, NOW - 2 * MINUTE, ErrorCategory.INVALID_CREDENTIALS)
        record(world, account_id, NOW - MINUTE, category, outcome)
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        await world.time.advance(14 * 60)
        assert world.scheduler.check_now(account_id, after_sign_in=True)
        await settle()

    play(world, script)


def test_a_first_sign_in_is_checked_at_once(world: World) -> None:
    account_id = world.account("first")

    async def script() -> None:
        assert world.scheduler.check_now(account_id, after_sign_in=True)
        await settle()

    play(world, script)
    assert world.scripted.fetched == ["first"]


REFUSALS = [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED]


@pytest.mark.parametrize("category", REFUSALS)
def test_no_check_after_a_sign_in_while_a_refusal_counts(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.account("first")

    async def script() -> None:
        assert world.scheduler.held_until(account_id) is None
        record(world, account_id, NOW, category)
        record(world, account_id, NOW + MINUTE, ErrorCategory.ACTION_REQUIRED)
        await world.time.advance(6 * 3600 - 1)
        assert world.scheduler.held_until(account_id) == NOW + 6 * HOUR
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        await world.time.advance(1)
        assert world.scheduler.held_until(account_id) is None
        assert world.scheduler.check_now(account_id, after_sign_in=True)
        await settle()

    play(world, script)


@pytest.mark.parametrize("category", REFUSALS)
def test_a_refused_refresh_counts_for_a_sign_in_too(world: World, category: ErrorCategory) -> None:
    account_id = world.account("kept", "keeping")
    world.keeping.failing.add("kept")
    world.keeping.category = category

    async def script() -> None:
        record(world, account_id, NOW)
        task = await world.start()
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept"]
        end = NOW + 20 * MINUTE + 6 * HOUR
        assert world.scheduler.held_until(account_id) == end
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        await world.finish(task)

    play(world, script)


def test_the_next_check_is_known(world: World) -> None:
    account_id = world.account("first")
    today, tomorrow = (slot_for(account_id, date(2026, 12, day), *WINDOW) for day in (23, 24))
    now = today + MINUTE

    def expected(*runs: tuple[datetime, ErrorCategory | None]) -> datetime | None:
        for started, category in runs:
            record(world, account_id, started, category)
        return world.scheduler.next_check(account_id)

    world.time.now = now
    down = ErrorCategory.PROVIDER_UNAVAILABLE
    # Never checked: at once.
    assert expected() == now
    assert expected((now, down)) == now + 5 * MINUTE
    assert expected((now + timedelta(seconds=1), None)) == tomorrow
    late = tomorrow - HOUR
    world.time.now = late
    assert expected((late, ErrorCategory.BLOCKED)) == late + 6 * HOUR
    world.repo.set_state(account_id, AccountState.ACTION_REQUIRED)
    assert expected() is None
    assert world.scheduler.next_check("no-such-account") is None


def test_the_next_check_is_the_one_the_loop_starts(world: World) -> None:
    account_id = world.account("first")
    record(world, account_id, NOW - 5 * MINUTE, ErrorCategory.RATE_LIMITED)

    async def script() -> None:
        moment = world.scheduler.next_check(account_id)
        assert moment is not None
        task = await world.start()
        await world.time.advance((moment - NOW).total_seconds() - 31)
        assert world.scripted.fetched == []
        await world.time.advance(61)
        assert world.scripted.fetched == ["first"]
        await world.finish(task)

    play(world, script)


def test_check_now_refuses_what_it_cannot_start(world: World) -> None:
    ids = [world.account(name) for name in ("a", "b", "c", "d")]
    paused = world.account("paused")
    world.repo.set_state(paused, AccountState.ACTION_REQUIRED)

    async def script() -> None:
        assert not world.scheduler.check_now(paused)
        assert not world.scheduler.check_now("no-such-account")
        async with world.runner.lock(ids[0]):
            assert not world.scheduler.check_now(ids[0])
        world.repo.no_accounts = True
        assert not world.scheduler.check_now(ids[0])
        world.repo.no_accounts = False
        held = [world.hold(name) for name in ("a", "b", "c")]
        assert all(world.scheduler.check_now(account_id) for account_id in ids[:3])
        assert not world.scheduler.check_now(ids[3])
        for event in held:
            event.set()
        await settle()
        world.stop.set()
        await world.scheduler.run(world.stop)
        assert not world.scheduler.check_now(ids[3])

    play(world, script)


def test_an_account_paused_before_its_task_starts_is_left_alone(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    account_id = world.account("first")

    async def script() -> None:
        assert world.scheduler.check_now(account_id)
        world.repo.set_state(account_id, AccountState.ACTION_REQUIRED)
        await settle()

    with caplog.at_level(logging.INFO):
        play(world, script)
    assert world.scripted.fetched == []
    assert world.runs(account_id) == []
    assert "skipped" in caplog.text


# Stopping


def test_stopping_waits_for_what_is_running(world: World) -> None:
    account_id = world.account("first")

    async def script() -> None:
        held = world.hold("first")
        task = await world.start()
        world.stop.set()
        await settle()
        await world.time.advance(9)
        assert not task.done()
        held.set()
        await asyncio.wait_for(task, 5)

    play(world, script)
    assert world.scripted.cancelled == []
    assert [item.outcome for item in world.runs(account_id)] == [RunOutcome.OK]


def test_stopping_cancels_after_ten_seconds_and_starts_nothing(world: World) -> None:
    account_id = world.account("first")

    async def script() -> None:
        world.hold("first")
        task = await world.start()
        world.stop.set()
        await settle()
        world.account("second")
        await world.time.advance(9)
        assert not task.done()
        await world.time.advance(1)
        await asyncio.wait_for(task, 5)

    play(world, script)
    assert world.scripted.cancelled == ["first"]
    assert world.scripted.fetched == ["first"]
    assert [item.outcome for item in world.runs(account_id)] == [RunOutcome.INTERRUPTED]


def test_stopping_during_a_refresh_saves_the_new_token(world: World) -> None:
    account_id = world.account("kept", "keeping")

    async def script() -> None:
        await world.runner.check(account_id)
        world.keeping.refreshing = asyncio.Event()
        task = await world.start()
        await world.time.advance(20 * 60)
        assert world.keeping.refreshed == ["kept"]
        world.stop.set()
        await settle()
        # The scheduler gives up waiting and cancels; the refresh still has to end.
        await world.time.advance(10)
        assert not task.done()
        world.keeping.refreshing.set()
        await asyncio.wait_for(task, 5)

    play(world, script)
    assert world.vault.load(account_id, "session") == {"token": "new-kept"}


def test_cancelling_the_loop_still_ends_what_is_running(world: World) -> None:
    account_id = world.account("first")

    async def script() -> None:
        world.hold("first")
        task = await world.start()
        task.cancel()
        await settle()
        await world.time.advance(10)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    play(world, script)
    assert [item.outcome for item in world.runs(account_id)] == [RunOutcome.INTERRUPTED]


def test_an_account_of_a_provider_that_is_off_waits_without_being_paused(world: World) -> None:
    account_id = world.account("gone", "removed")

    async def script() -> None:
        task = await world.start()
        for _ in range(3):
            await world.time.advance(30)
        assert not world.scheduler.check_now(account_id)
        assert not world.scheduler.check_now(account_id, after_sign_in=True)
        assert world.scheduler.next_check(account_id) is None
        await world.time.advance(DAY.total_seconds())
        assert world.runs(account_id) == [] and world.scripted.fetched == []
        (account,) = world.repo.list_accounts()
        assert account.state is AccountState.NEW

        # On again, it is checked as any other account.
        world.registry._connectors["removed"] = world.scripted
        assert world.scheduler.next_check(account_id) == world.time.clock()
        await world.time.advance(30)
        assert world.scripted.fetched == ["gone"]
        await world.finish(task)

    play(world, script)


def test_no_session_is_kept_alive_for_a_provider_that_is_off(world: World) -> None:
    account_id = world.account("kept", "keeping")

    async def script() -> None:
        task = await world.start()
        fetched = list(world.keeping.fetched)
        del world.registry._connectors["keeping"]
        await world.time.advance(DAY.total_seconds())
        assert world.keeping.fetched == fetched and world.keeping.refreshed == []
        assert len(world.runs(account_id)) == 1
        await world.finish(task)

    play(world, script)


# The login limit, and checking during a refusal


def test_pressing_check_now_through_an_outage_signs_in_eight_times_a_day(world: World) -> None:
    account_id = world.signed_out("first")
    world.scripted.failing.add("first")

    async def script() -> None:
        task = await world.start()
        for _ in range(24 * 4):
            world.scheduler.check_now(account_id)
            await settle()
            await world.time.advance(15 * 60 - 30)
            await world.time.advance(30)
        await world.finish(task)

    sent: list[datetime] = []
    count = world.attempts.add

    def counted(account_id: str) -> None:
        sent.append(world.time.clock())
        count(account_id)

    world.attempts.add = counted  # type: ignore[method-assign]
    play(world, script)
    assert world.time.clock() - NOW >= DAY
    # One more may follow at the very moment the first is a day old.
    assert sum(at < NOW + DAY for at in sent) == 8
    assert ErrorCategory.LOGIN_LIMIT in {item.category for item in world.runs(account_id)}


def limited_run(started: datetime) -> CheckRun:
    return run(started, RunOutcome.FAILED, ErrorCategory.LOGIN_LIMIT)


def decide_limited(
    runs: list[CheckRun],
    now: datetime,
    until: datetime | None,
    state: AccountState = AccountState.OK,
) -> str | None:
    return next_action(
        account(state),
        runs,
        now,
        window=WINDOW,
        keep_alive=None,
        last_session_save=None,
        limited_until=until,
    )


def test_a_limited_check_is_due_when_the_limit_ends() -> None:
    runs = [limited_run(NOW)]
    end = NOW + 3 * HOUR
    assert decide_limited(runs, end - MINUTE, end) is None
    assert decide_limited(runs, end, end) == "check"
    # After a restart the count is gone.
    assert decide_limited(runs, NOW, None) == "check"
    assert decide_limited(runs, end, end, AccountState.ACTION_REQUIRED) is None


def test_nothing_is_held_back_before_a_check_is_stopped() -> None:
    assert decide_limited([], NOW, NOW + HOUR) == "check"


def test_a_limited_check_after_a_success_is_not_followed_up() -> None:
    runs = [limited_run(NOW), run(NOW - HOUR)]
    assert decide_limited(runs, NOW + HOUR, None) is None


def test_a_refusal_wins_over_the_end_of_the_limit() -> None:
    runs = [limited_run(NOW), run(NOW - HOUR, RunOutcome.FAILED, ErrorCategory.BLOCKED)]
    assert decide_limited(runs, NOW + 4 * HOUR, NOW + HOUR) is None
    assert decide_limited(runs, NOW + 5 * HOUR, NOW + HOUR) == "check"


def test_limited_runs_use_up_no_retry() -> None:
    down = ErrorCategory.PROVIDER_UNAVAILABLE
    failed = [run(NOW - n * HOUR, RunOutcome.FAILED, down) for n in (3, 2, 1)]
    stopped = [limited_run(NOW - n * MINUTE) for n in (50, 40, 30, 20)]
    # Three sent: one retry is left, 45 minutes after the last of them.
    last = run(NOW, RunOutcome.FAILED, down)
    assert decide_limited([*failed[1:], *stopped, last], NOW + 45 * MINUTE, None) == "check"
    assert decide_limited([*failed, *stopped, last], NOW + DAY / 3, None) is None


def test_a_limited_check_is_made_as_soon_as_the_limit_allows(world: World) -> None:
    account_id = world.signed_out("first")

    async def script() -> None:
        for _ in range(3):
            world.attempts.add(account_id)
        task = await world.start()
        assert [item.category for item in world.runs(account_id)] == [ErrorCategory.LOGIN_LIMIT]
        assert world.scheduler.held_until(account_id) is None
        assert world.scheduler.next_check(account_id) == NOW + 15 * MINUTE
        # A sign-in meanwhile moves it.
        await world.time.advance(10 * 60)
        for _ in range(3):
            world.attempts.add(account_id)
        assert world.scheduler.next_check(account_id) == NOW + 25 * MINUTE
        await world.time.advance(15 * 60 - 30)
        assert len(world.runs(account_id)) == 1
        await world.time.advance(30)
        assert world.scripted.logins == ["first"]
        await world.finish(task)

    play(world, script)


def test_a_limited_check_starts_no_cooldown(world: World) -> None:
    account_id = world.signed_out("first")

    async def script() -> None:
        for _ in range(3):
            world.attempts.add(account_id)
        await world.time.advance(14 * 60)
        assert world.scheduler.check_now(account_id)
        await settle()
        assert world.scheduler.cooling_until(account_id) is None
        await world.time.advance(60)
        assert world.scheduler.check_now(account_id)
        await settle()
        assert world.scripted.logins == ["first"]
        assert world.scheduler.cooling_until(account_id) == world.time.clock() + 15 * MINUTE

    play(world, script)


def test_many_limited_runs_do_not_hide_a_refusal(world: World) -> None:
    account_id = world.signed_out("first")
    record(world, account_id, NOW - HOUR, ErrorCategory.BLOCKED)
    for n in range(40):
        record(world, account_id, NOW - timedelta(seconds=40 - n), ErrorCategory.LOGIN_LIMIT)
    assert world.scheduler.held_until(account_id) == NOW + 5 * HOUR


def test_a_later_success_ends_the_stand_off(world: World) -> None:
    account_id = world.account("kept", "keeping")
    record(world, account_id, NOW - HOUR, ErrorCategory.BLOCKED)
    at = (NOW - HOUR).isoformat()
    note = {"at": at, "answered": at, "result": "rate_limited", "outages": 0}
    note |= {"session": None, "told": None, "logged": None}
    world.repo.save_renewal(account_id, json.dumps(note).encode())
    record(world, account_id, NOW - 30 * MINUTE, outcome=RunOutcome.PARTIAL)
    assert world.scheduler.held_until(account_id) == NOW + 5 * HOUR
    record(world, account_id, NOW - 20 * MINUTE)
    assert world.scheduler.held_until(account_id) is None
    # A refusal after it counts again.
    record(world, account_id, NOW - 10 * MINUTE, ErrorCategory.BLOCKED)
    assert world.scheduler.held_until(account_id) == NOW + 6 * HOUR - 10 * MINUTE


def test_automatic_checks_and_check_now_together_stay_within_the_limit(world: World) -> None:
    account_id = world.signed_out("first")
    world.scripted.failing.add("first")
    sent: list[datetime] = []
    count = world.attempts.add

    def counted(account_id: str) -> None:
        sent.append(world.time.clock())
        count(account_id)

    world.attempts.add = counted  # type: ignore[method-assign]

    async def script() -> None:
        task = await world.start()
        for step in range(3 * 24 * 4):
            # The owner keeps pressing on the first day only.
            if step < 24 * 4:
                world.scheduler.check_now(account_id)
            await settle()
            await world.time.advance(15 * 60)
        await world.finish(task)

    play(world, script)
    assert all(sum(start <= at < start + DAY for at in sent) <= 8 for start in sent)
    assert sum(at < NOW + DAY for at in sent) == 8
    # The checks of the later days still happen.
    assert sum(at >= NOW + DAY for at in sent) >= 4


def test_a_day_that_starts_limited_still_gets_its_check(world: World) -> None:
    account_id = world.signed_out("first")
    today = slot_for(account_id, date(2026, 12, 24), *WINDOW)

    async def script() -> None:
        # Eight sign-ins an hour before the slot of the 24th.
        world.time.now = today - HOUR
        record(world, account_id, world.time.now)
        for _ in range(8):
            world.attempts.add(account_id)
        task = await world.start()
        await world.time.advance(HOUR.total_seconds())
        assert world.runs(account_id)[0].category == ErrorCategory.LOGIN_LIMIT
        await world.time.advance((23 * HOUR).total_seconds() - 30)
        assert world.scripted.logins == []
        await world.time.advance(30)
        assert world.scripted.logins == ["first"]
        await world.finish(task)

    play(world, script)


@pytest.mark.parametrize("category", REFUSALS)
def test_check_now_keeps_away_from_a_refusing_provider_unless_told(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.signed_out("first")
    # No session comes of it, so each check has to sign in.
    world.scripted.failing.add("first")

    async def script() -> None:
        record(world, account_id, NOW - HOUR, category)
        assert not world.scheduler.check_now(account_id)
        assert world.scheduler.check_now(account_id, anyway=True)
        await settle()
        assert world.scripted.logins == ["first"]
        # The cooldown still applies.
        assert not world.scheduler.check_now(account_id, anyway=True)
        await world.time.advance(15 * 60)
        # And so does the limit.
        for _ in range(3):
            world.attempts.add(account_id)
        assert world.scheduler.check_now(account_id, anyway=True)
        await settle()
        assert world.scripted.logins == ["first"]
        assert world.runs(account_id)[0].category == ErrorCategory.LOGIN_LIMIT

    play(world, script)


def test_anyway_does_not_override_a_paused_or_switched_off_account(world: World) -> None:
    paused = world.signed_out("first")
    world.repo.set_state(paused, AccountState.ACTION_REQUIRED)
    off = world.account("gone", "removed")

    async def script() -> None:
        assert not world.scheduler.check_now(paused, anyway=True)
        assert not world.scheduler.check_now(off, anyway=True)

    play(world, script)


# Runs dated ahead, because the clock was set back


@pytest.mark.parametrize("ahead", [2 * MINUTE, 30 * MINUTE, 5 * HOUR])
def test_a_limited_run_dated_ahead_causes_no_stream_of_checks(
    world: World, ahead: timedelta
) -> None:
    account_id = world.account("first")
    world.scripted.failing.add("first")
    record(world, account_id, NOW + ahead, ErrorCategory.LOGIN_LIMIT)

    async def script() -> None:
        task = await world.start()
        for _ in range(2 * 120):
            await world.time.advance(30)
        # The check, its three retries, and one more once the run is no longer ahead.
        assert len(world.scripted.fetched) <= 5
        await world.finish(task)

    play(world, script)


def test_a_limited_check_is_not_followed_up_right_after_another_check() -> None:
    down = ErrorCategory.PROVIDER_UNAVAILABLE
    runs = [limited_run(NOW), run(NOW - 5 * MINUTE, RunOutcome.FAILED, down)]
    assert decide_limited(runs, NOW + 9 * MINUTE, None) is None
    assert decide_limited(runs, NOW + 10 * MINUTE, None) == "check"


def test_a_success_dated_ahead_ends_no_hold_and_cancels_no_follow_up(world: World) -> None:
    account_id = world.account("kept", "keeping")
    record(world, account_id, NOW + 5 * HOUR)
    record(world, account_id, NOW - MINUTE, ErrorCategory.BLOCKED)
    assert world.scheduler.held_until(account_id) == NOW - MINUTE + 6 * HOUR
    assert decide_limited([run(NOW + HOUR), limited_run(NOW - MINUTE)], NOW, None) == "check"


def test_a_run_dated_ahead_does_not_hide_a_stopped_one(world: World) -> None:
    account_id = world.signed_out("first")
    record(world, account_id, NOW + 5 * HOUR, ErrorCategory.PROVIDER_UNAVAILABLE)
    record(world, account_id, NOW, ErrorCategory.LOGIN_LIMIT)
    for _ in range(3):
        world.attempts.add(account_id)
    assert world.scheduler.stopped_until(account_id) is not None


# Asking again while the limit holds


def expired_and_limited(world: World) -> str:
    """An account whose session no longer works, with no sign-in left."""
    account_id = world.account("first")
    world.vault.store(account_id, "credentials", {"username": "first"})
    world.scripted.expired.add("first")

    async def expired(ctx: Context, session: Session) -> Snapshot:
        world.scripted.fetched.append("first")
        raise SessionExpired

    world.scripted.fetch = expired  # type: ignore[method-assign]
    for _ in range(3):
        world.attempts.add(account_id)
    return account_id


@pytest.mark.parametrize("anyway", [False, True])
def test_pressing_check_now_while_limited_contacts_the_provider_once(
    world: World, anyway: bool
) -> None:
    account_id = expired_and_limited(world)

    async def script() -> None:
        for _ in range(50):
            world.scheduler.check_now(account_id, anyway=anyway)
            await settle()
            await world.time.advance(1)
        assert world.scripted.fetched == ["first"] and world.scripted.refreshed == ["first"]
        assert len(world.runs(account_id)) == 1
        assert world.scheduler.stopped_until(account_id) == NOW + 15 * MINUTE
        await world.time.advance(15 * 60)
        assert world.scheduler.stopped_until(account_id) is None
        assert world.scheduler.check_now(account_id, anyway=anyway)
        await settle()

    play(world, script)


def test_a_session_saved_since_lets_a_check_start(world: World) -> None:
    account_id = world.signed_out("first")

    async def script() -> None:
        for _ in range(3):
            world.attempts.add(account_id)
        assert world.scheduler.check_now(account_id)
        await settle()
        assert not world.scheduler.check_now(account_id)
        # The check that follows a sign-in is never held back by the limit.
        world.vault.store(account_id, "session", {"token": "first"})
        assert world.scheduler.stopped_until(account_id) is not None
        await world.time.advance(1)
        world.vault.store(account_id, "session", {"token": "first"})
        assert world.scheduler.stopped_until(account_id) is None
        assert world.scheduler.check_now(account_id)
        await settle()
        assert world.scripted.fetched == ["first"]

    play(world, script)


def test_a_session_dated_ahead_lets_no_check_start(world: World) -> None:
    account_id = world.signed_out("first")
    record(world, account_id, NOW, ErrorCategory.LOGIN_LIMIT)
    for _ in range(3):
        world.attempts.add(account_id)
    world.time.now = NOW + HOUR
    world.vault.store(account_id, "session", {"token": "first"})
    world.time.now = NOW + MINUTE
    assert world.scheduler.stopped_until(account_id) is not None


def test_the_check_after_a_sign_in_starts_at_once(world: World) -> None:
    account_id = world.signed_out("first")

    async def script() -> None:
        record(world, account_id, NOW, ErrorCategory.LOGIN_LIMIT)
        for _ in range(3):
            world.attempts.add(account_id)
        world.vault.store(account_id, "session", {"token": "first"})
        assert world.scheduler.check_now(account_id, after_sign_in=True)
        await settle()

    play(world, script)


def test_a_limited_check_follows_at_once_when_a_session_arrives(world: World) -> None:
    account_id = world.signed_out("first")

    async def script() -> None:
        for _ in range(8):
            world.attempts.add(account_id)
        task = await world.start()
        assert world.scripted.fetched == []
        await world.time.advance(30)
        world.vault.store(account_id, "session", {"token": "first"})
        assert world.scheduler.next_check(account_id) == world.time.clock()
        await world.time.advance(30)
        assert world.scripted.fetched == ["first"]
        await world.finish(task)

    play(world, script)


# Keeping a session alive

HALF_HOURLY = timedelta(minutes=30)


def half_hourly(world: World) -> str:
    """An account as Vodafone's: signed in, and renewed every 30 minutes."""
    world.keeping.manifest = replace(world.keeping.manifest, keep_alive=HALF_HOURLY)
    account_id = world.account("kept", "keeping")
    record(world, account_id, NOW)
    return account_id


def restart(world: World) -> None:
    """Another process on the same database."""
    world.stop = asyncio.Event()
    world.runner = Runner(
        world.repo,
        world.vault,
        world.registry,
        world.time.clock,
        world.attempts,
        save_waits=(timedelta(),),
    )
    world.scheduler = Scheduler(
        world.runner,
        world.repo,
        world.registry,
        world.time.clock,
        window=WINDOW,
        sleep=world.time.sleep,
    )


async def renewals_at(world: World, minutes: int, down: range = range(0)) -> list[int]:
    """Look once a minute, and give the minutes at which a renewal was asked for."""
    found = []
    for minute in range(1, minutes + 1):
        if minute in down:
            world.keeping.failing.add("kept")
        else:
            world.keeping.failing.discard("kept")
        before = len(world.keeping.refreshed)
        await world.time.advance(60)
        found += [minute] * (len(world.keeping.refreshed) - before)
    return found


def test_after_a_sleep_of_three_hours_it_renews_within_one_look(world: World) -> None:
    half_hourly(world)

    async def script() -> None:
        task = await world.start()
        # The wall clock moved; the timers of the process did not.
        world.time.now += 3 * HOUR
        await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"]
        assert await renewals_at(world, 29) == []
        await world.finish(task)

    play(world, script)


def test_an_outage_of_forty_minutes_loses_no_turn(world: World) -> None:
    account_id = half_hourly(world)

    async def script() -> None:
        task = await world.start()
        minutes = await renewals_at(world, 100, down=range(20, 60))
        # The pauses grow, and after the first success the rhythm is the usual one.
        assert minutes == [30, 35, 45, 65, 95]
        await world.finish(task)

    play(world, script)
    assert world.repo.list_accounts()[0].state is AccountState.NEW
    assert len(world.runs(account_id)) == 1


def test_the_pause_never_exceeds_the_interval_and_starts_over(world: World) -> None:
    half_hourly(world)

    async def script() -> None:
        task = await world.start()
        minutes = await renewals_at(world, 130, down=range(1, 121))
        assert minutes == [30, 35, 45, 65, 95, 125]
        assert await renewals_at(world, 40, down=range(20, 28)) == [25, 30]
        await world.finish(task)

    play(world, script)


def test_another_failure_than_an_outage_waits_the_interval(world: World) -> None:
    half_hourly(world)
    world.keeping.category = ErrorCategory.FORMAT_CHANGED

    async def script() -> None:
        task = await world.start()
        assert await renewals_at(world, 100, down=range(1, 101)) == [30, 60, 90]
        await world.finish(task)

    play(world, script)


def test_restarts_again_and_again_cause_no_burst(world: World) -> None:
    half_hourly(world)

    async def script() -> None:
        world.time.now += HOUR
        world.keeping.failing.add("kept")
        for _ in range(20):
            restart(world)
            task = await world.start()
            await world.finish(task)
            await world.time.advance(50)
        # Twenty minutes of starting every minute: at 0, 5 and 15.
        assert len(world.keeping.refreshed) == 3

    play(world, script)


@pytest.mark.parametrize("jump", [-10 * HOUR, -10 * MINUTE, 2 * DAY])
def test_a_clock_that_jumps_causes_one_renewal_and_then_the_usual(
    world: World, jump: timedelta
) -> None:
    half_hourly(world)
    # No check is due, however the clock jumps.
    record(world, world.repo.list_accounts()[0].id, NOW + 3 * DAY)

    async def script() -> None:
        task = await world.start()
        world.time.now += jump
        record(world, world.repo.list_accounts()[0].id, world.time.now)
        assert await renewals_at(world, 61) == [1, 31, 61]
        await world.finish(task)

    play(world, script)


@pytest.mark.parametrize(
    ("pause", "due"), [(None, HOUR), (5 * MINUTE, 5 * MINUTE)], ids=["usual", "paused"]
)
def test_after_an_attempt_without_a_new_session_the_pause_counts(
    pause: timedelta | None, due: timedelta
) -> None:
    def at(now: datetime) -> str | None:
        return next_action(
            account(),
            [run(SLOT)],
            now,
            window=WINDOW,
            keep_alive=HOUR,
            last_session_save=NOW - DAY,
            last_keep_alive=NOW,
            retry_after=pause,
        )

    assert at(NOW + due - timedelta(seconds=1)) is None
    assert at(NOW + due) == "keep_alive"


def test_a_check_and_a_keep_alive_never_run_at_once(world: World) -> None:
    account_id = half_hourly(world)

    async def script() -> None:
        world.time.now += HOUR
        world.keeping.refreshing = asyncio.Event()
        checking = asyncio.create_task(world.runner.check(account_id))
        await settle()
        keeping = asyncio.create_task(world.runner.keep_alive(account_id))
        task = await world.start()
        await world.time.advance(30)
        assert world.keeping.refreshed == ["kept"]
        assert world.keeping.fetched == []
        world.keeping.refreshing.set()
        await asyncio.gather(checking, keeping)
        assert world.keeping.fetched == ["new-kept"]
        assert world.keeping.refreshed == ["kept", "new-kept"]
        await world.finish(task)

    play(world, script)


async def restarting(world: World, every: int, times: int) -> None:
    """A new process every so many minutes, which looks each minute."""
    for _ in range(times):
        restart(world)
        task = await world.start()
        for _ in range(every):
            await world.time.advance(60)
        await world.finish(task)


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_the_pause_after_a_refusal_survives_restarts(world: World, category: ErrorCategory) -> None:
    half_hourly(world)
    world.keeping.failing.add("kept")
    world.keeping.category = category

    async def script() -> None:
        world.time.now += HOUR
        await restarting(world, 6, 50)
        assert len(world.keeping.refreshed) == 1
        await restarting(world, 6, 12)
        assert len(world.keeping.refreshed) == 2

    play(world, script)


def test_the_growing_pause_survives_restarts(world: World) -> None:
    half_hourly(world)
    world.keeping.failing.add("kept")

    async def script() -> None:
        world.time.now += HOUR
        # At 0, 5, 15, 35 and then every 30 minutes, give or take the restarts.
        await restarting(world, 6, 10)
        assert len(world.keeping.refreshed) == 4

    play(world, script)


AHEAD = [10 * HOUR, 5 * MINUTE]


@pytest.mark.parametrize("ahead", AHEAD)
def test_a_refusal_noted_by_a_clock_that_was_ahead_blocks_no_new_session(
    world: World, ahead: timedelta
) -> None:
    account_id = half_hourly(world)
    record(world, account_id, NOW + 3 * DAY)

    async def script() -> None:
        world.time.now += HOUR + ahead
        world.keeping.expired.add("kept")
        assert await world.runner.keep_alive(account_id) is Refresh.REFUSED
        # The clock is corrected, and the owner signs in.
        world.time.now -= ahead
        world.keeping.expired.clear()
        world.vault.store(account_id, "session", {"token": "kept"})
        record(world, account_id, world.time.now)
        task = await world.start()
        assert await renewals_at(world, 61) == [30, 60]
        await world.finish(task)

    play(world, script)


@pytest.mark.parametrize("ahead", AHEAD)
def test_a_hold_noted_by_a_clock_that_was_ahead_lasts_six_hours_at_most(
    world: World, ahead: timedelta
) -> None:
    account_id = half_hourly(world)
    record(world, account_id, NOW + 3 * DAY)

    async def script() -> None:
        world.time.now += HOUR + ahead
        world.keeping.failing.add("kept")
        world.keeping.category = ErrorCategory.RATE_LIMITED
        await world.runner.keep_alive(account_id)
        world.time.now -= ahead
        world.keeping.failing.clear()
        corrected = world.time.now
        until = world.scheduler.held_until(account_id)
        assert until is not None and until - corrected <= 6 * HOUR
        record(world, account_id, corrected)
        world.time.now = until - 30 * timedelta(seconds=1)
        task = await world.start()
        assert len(world.keeping.refreshed) == 1
        await world.time.advance(30)
        assert len(world.keeping.refreshed) == 2
        await world.finish(task)

    play(world, script)


def test_stopping_tries_once_more_to_save_a_held_session(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = half_hourly(world)
    restart(world)
    store = world.vault.store
    full = True

    def guarded(account: str, kind: Any, value: dict[str, Any], **at: datetime) -> None:
        if full:
            raise OperationalError("insert", {}, Exception("disk full"))
        store(account, kind, value, **at)

    async def script() -> None:
        nonlocal full
        world.time.now += HOUR
        world.keeping.refreshing = asyncio.Event()
        world.keeping.refreshing.set()
        monkeypatch.setattr(world.vault, "store", guarded)
        task = await world.start()
        assert world.vault.load(account_id, "session") == {"token": "kept"}
        full = False
        await world.finish(task)
        assert world.vault.load(account_id, "session") == {"token": "new-kept"}

    play(world, script)


@pytest.mark.parametrize("busy", [False, True])
def test_a_held_session_is_saved_at_the_next_look_of_an_idle_account(
    world: World, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    account_id = half_hourly(world)
    restart(world)
    store = world.vault.store
    full = True

    def guarded(account: str, kind: Any, value: dict[str, Any], **at: datetime) -> None:
        if full:
            raise OperationalError("insert", {}, Exception("disk full"))
        store(account, kind, value, **at)

    async def script() -> None:
        nonlocal full
        world.time.now += HOUR
        world.keeping.refreshing = asyncio.Event()
        world.keeping.refreshing.set()
        monkeypatch.setattr(world.vault, "store", guarded)
        task = await world.start()
        full = False
        lock = world.runner.lock(account_id)
        if busy:
            await lock.acquire()
        await world.time.advance(30)
        saved = world.vault.load(account_id, "session")
        assert saved == {"token": "kept" if busy else "new-kept"}
        assert world.keeping.refreshed == ["kept"]
        if busy:
            lock.release()
        await world.finish(task)

    play(world, script)


def test_a_refused_run_dated_ahead_holds_for_six_hours_at_most(world: World) -> None:
    account_id = half_hourly(world)
    record(world, account_id, NOW + 10 * HOUR, ErrorCategory.RATE_LIMITED)

    async def script() -> None:
        until = world.scheduler.held_until(account_id)
        assert until == NOW + 6 * HOUR
        task = await world.start()
        await world.time.advance(6 * 3600 - 30)
        assert world.keeping.refreshed == []
        assert world.scheduler.held_until(account_id) == until
        await world.time.advance(30)
        assert world.scheduler.held_until(account_id) is None
        assert world.keeping.refreshed == ["kept"]
        await world.finish(task)

    play(world, script)
