"""When each account is checked.

Too often may get the owner blocked and never means missed bills, so: one check a day at a
time of the account's own, a few retries after a temporary failure, only one after an answer
that was not understood, distance from a provider
that has refused us, and nothing for an account that waits for its owner or whose provider is
switched off. A check that the login limit stopped is made once the limit allows it, or once a
session has been saved; until then asking for one does not start it either.

A clock that was set back leaves runs dated ahead. They must not cause checks, or end what
holds checks back. A refusal among them counts from when it was first seen ahead, so that its
hold ends.

A session that is kept alive is renewed once it is older than the interval of its connector,
also right after the computer slept. After an attempt that brought no new session, the pause
of the runner counts instead. A session that the provider refused to renew is not sent again.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from bill_collector.connectors.base import ErrorCategory
from bill_collector.connectors.registry import Registry
from bill_collector.logs import SafeLogger
from bill_collector.runner import (
    CLOCK_SLACK,
    PAUSED,
    AccountPausedError,
    KeepAlive,
    ProviderOffError,
    Runner,
)
from bill_collector.storage.repo import Account, CheckRun, NotFoundError, Repo, RunOutcome

_log = logging.getLogger(__name__)

_LOCAL = ZoneInfo("Europe/Bucharest")
_TICK = timedelta(seconds=30)
_STOP_WAIT = timedelta(seconds=10)
_COOLDOWN = timedelta(minutes=15)
_RETRIES = (timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=45))
_AT_ONCE = 3
# A run further ahead of the clock than this was recorded while the clock was wrong. Counting
# it would stop the checks until that time comes.
_AHEAD = timedelta(days=1)
# Failures that may pass by themselves. No category means our own vault failed.
_TEMPORARY = frozenset({None, ErrorCategory.PROVIDER_UNAVAILABLE, ErrorCategory.FORMAT_CHANGED})
# The provider told us to keep away.
REFUSALS = frozenset({ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED})
_STAND_OFF = timedelta(hours=6)
# After these a check waits for the owner, who has just come if there was a sign-in.
_WAITED = frozenset({ErrorCategory.INVALID_CREDENTIALS, ErrorCategory.ACTION_REQUIRED})
# After an error of our own, so that a fault such as a full disk is not met every look.
_HOLD = timedelta(minutes=5)
# Longer than any check can take, so a finish time beyond it comes from a wrong clock.
_LONGEST = timedelta(hours=1)
# Covers every attempt that can start within the stand-off. Runs that the login limit stopped
# are not counted, as there is no limit to how many there are.
_ENOUGH = 32

Action = Literal["check", "keep_alive"]


def slot_for(account_id: str, day: date, start: time, end: time) -> datetime:
    """When on ``day`` the account is checked: a fixed local time in the window, in UTC.

    On a clock-change day a local time that is missing or doubled still means one instant.
    """
    first, after = (t.hour * 3600 + t.minute * 60 + t.second for t in (start, end))
    digest = int.from_bytes(sha256(account_id.encode()).digest())
    offset = first + digest % max(after - first, 1)
    local = datetime.combine(day, time(), _LOCAL) + timedelta(seconds=offset)
    return local.astimezone(UTC)


def _latest_slot(account_id: str, now: datetime, window: tuple[time, time]) -> datetime:
    today = now.astimezone(_LOCAL).date()
    slot = slot_for(account_id, today, *window)
    return slot if slot <= now else slot_for(account_id, today - timedelta(days=1), *window)


def _started(run: CheckRun) -> datetime:
    return run.started_at


def _past(runs: Sequence[CheckRun], now: datetime) -> list[CheckRun]:
    """Without the runs that are dated ahead: only these may let anything happen."""
    return [run for run in runs if run.started_at <= now]


def _limited_run(run: CheckRun) -> bool:
    return run.category == ErrorCategory.LOGIN_LIMIT


def _believable(runs: Sequence[CheckRun], now: datetime) -> list[CheckRun]:
    """The runs that the rules go by, seen at the real time.

    Those dated ahead still count where they hold something back. One that the login limit
    stopped holds nothing back and would make a check due at every look, so it does not count.
    """
    near = [run for run in runs if run.started_at <= now + _AHEAD]
    return [run for run in near if run.started_at <= now or not _limited_run(run)]


def _sent(runs: Sequence[CheckRun]) -> list[CheckRun]:
    """Without the runs that the login limit stopped: no password was sent in those."""
    return [run for run in runs if not _limited_run(run)]


def _temporary(run: CheckRun) -> bool:
    """Whether a run that is over, or should be, failed in a way worth retrying."""
    if run.outcome is RunOutcome.FAILED:
        return run.category in _TEMPORARY
    # Running here means the run could not be closed.
    return run.outcome is not RunOutcome.OK


def _not_understood(run: CheckRun) -> bool:
    """Whether an answer came that was not understood, or not in full.

    That is rarely gone within the hour, and each repeat may send the password again.
    """
    if run.outcome is RunOutcome.PARTIAL:
        return True
    return run.outcome is RunOutcome.FAILED and run.category == ErrorCategory.FORMAT_CHANGED


def _over(run: CheckRun) -> datetime:
    """When a run ended, or its start if the recorded end cannot be right."""
    finished = run.finished_at
    if finished is None or not timedelta() <= finished - run.started_at <= _LONGEST:
        return run.started_at
    return finished


def _waits_for_limit(
    runs: Sequence[CheckRun],
    now: datetime,
    limited_until: datetime | None,
    session_saved: datetime | None,
) -> bool:
    """Whether another check would only meet the login limit again.

    Asked only once the limit has stopped one, as a check with a working session needs no
    password. A session saved after that run may be a working one.
    """
    last = max(_past(runs, now), key=_started, default=None)
    if last is None or not _limited_run(last):
        return False
    if limited_until is None or now >= limited_until:
        return False
    return session_saved is None or not _over(last) < session_saved <= now


def _just_signed_in(last_sign_in: datetime | None, now: datetime) -> bool:
    """Whether the owner tried to sign in too recently for anything to follow."""
    if last_sign_in is None or last_sign_in > now + _AHEAD:
        return False
    return now - last_sign_in < _COOLDOWN


def _retry_due(attempts: Sequence[CheckRun], now: datetime) -> bool:
    """Whether the latest of these attempts at one slot is to be followed by another."""
    last = max(attempts, key=_started)
    if len(attempts) > len(_RETRIES) or not _temporary(last):
        return False
    if not _not_understood(last):
        return now >= _over(last) + _RETRIES[len(attempts) - 1]
    # Only the first such answer of a slot is followed by another attempt.
    return sum(map(_not_understood, attempts)) == 1 and now >= _over(last) + _RETRIES[0]


def _check_due(
    account: Account,
    runs: Sequence[CheckRun],
    now: datetime,
    window: tuple[time, time],
    limited_until: datetime | None,
    session_saved: datetime | None,
) -> bool:
    if _just_signed_in(account.last_sign_in_at, now):
        return False
    slot = _latest_slot(account.id, now, window)
    this_slot = [run for run in runs if run.started_at >= slot]
    if not this_slot:
        # Delayed if need be, and still the check of this slot.
        sent = _sent(runs)
        return not sent or now - max(map(_started, sent)) >= _COOLDOWN
    so_far = _past(this_slot, now)
    if not so_far or not _limited_run(max(so_far, key=_started)):
        return _retry_due(_sent(this_slot), now)
    # Stopped by the login limit: still to be made, unless the slot has had its success.
    if any(run.outcome is RunOutcome.OK for run in so_far):
        return False
    if any(now - run.started_at < _COOLDOWN for run in _sent(_past(runs, now))):
        return False
    return not _waits_for_limit(runs, now, limited_until, session_saved)


def _refresh_due(
    now: datetime,
    interval: timedelta,
    saved: datetime,
    attempted: datetime | None,
    retry_after: timedelta,
) -> bool:
    # A moment ahead of the clock comes from a wrong one. Believing it would stop the renewals,
    # and the one renewal that follows from not believing it dates the session rightly again.
    if attempted is not None and attempted <= now + CLOCK_SLACK:
        return now - attempted >= retry_after
    return saved > now + CLOCK_SLACK or now - saved >= interval


def _hold_end(
    runs: Sequence[CheckRun], now: datetime, answer: tuple[datetime, KeepAlive] | None
) -> datetime | None:
    """Until when to stay away from a provider that refused us, or ``None`` if not now.

    A check that succeeded since then, and is not dated ahead, shows that the provider takes us
    again.
    """
    refused = [_over(run) for run in runs if run.category in REFUSALS]
    if answer is not None and answer[1] in REFUSALS:
        refused.append(answer[0])
    if not refused or now >= max(refused) + _STAND_OFF:
        return None
    latest = max(refused)
    if any(run.outcome is RunOutcome.OK and run.started_at > latest for run in _past(runs, now)):
        return None
    return latest + _STAND_OFF


def _trusted(
    answer: tuple[datetime, KeepAlive] | None, now: datetime
) -> tuple[datetime, KeepAlive] | None:
    """The answer, unless it is dated so far ahead that the clock must have been wrong."""
    return answer if answer is not None and answer[0] <= now + _AHEAD else None


def next_action(
    account: Account,
    runs: Sequence[CheckRun],
    now: datetime,
    *,
    window: tuple[time, time],
    keep_alive: timedelta | None,
    last_session_save: datetime | None,
    last_keep_alive: datetime | None = None,
    last_answer: tuple[datetime, KeepAlive] | None = None,
    limited_until: datetime | None = None,
    retry_after: timedelta | None = None,
    session_refused: bool = False,
) -> Action | None:
    """What is due for an account that nothing is being done with at the moment.

    ``runs`` are its latest runs, ``keep_alive`` the interval its connector declares, and
    ``last_session_save`` is ``None`` if no session is stored. ``last_answer`` is when the
    latest renewal ended and how, ``session_refused`` whether the provider refused to renew the
    session that is stored now, and ``limited_until`` until when the login limit holds.
    ``last_keep_alive`` is when the latest renewal was attempted that left the stored session as
    it was, and ``retry_after`` how long to wait after that; without it, the interval.
    ``last_session_save`` also tells whether a check stopped by that limit may go ahead.
    """
    if account.state in PAUSED:
        return None
    runs = _believable(runs, now)
    last_answer = _trusted(last_answer, now)
    if _hold_end(runs, now, last_answer) is not None:
        return None
    if _check_due(account, runs, now, window, limited_until, last_session_save):
        return "check"
    if keep_alive is None or last_session_save is None or session_refused:
        return None
    pause = keep_alive if retry_after is None else retry_after
    due = _refresh_due(now, keep_alive, last_session_save, last_keep_alive, pause)
    return "keep_alive" if due else None


def can_check_now(
    runs: Sequence[CheckRun], now: datetime, last_sign_in: datetime | None = None
) -> bool:
    """Whether the last attempt started long enough ago for the owner to ask for another."""
    if _just_signed_in(last_sign_in, now):
        return False
    last = max(map(_started, _sent(_believable(runs, now))), default=None)
    return last is None or now - last >= _COOLDOWN


def _was_waited_for(runs: Sequence[CheckRun], now: datetime) -> bool:
    """Whether the last run that ended is the reason why a sign-in was needed."""
    finished = [run for run in _sent(_believable(runs, now)) if run.finished_at is not None]
    last = max(finished, key=_started, default=None)
    return last is not None and last.category in _WAITED


def _cooling_down(
    account: Account, runs: Sequence[CheckRun], now: datetime, *, after_sign_in: bool
) -> bool:
    """Whether the last attempt is too recent for another one.

    A check that follows a sign-in uses its session, so that sign-in is no reason to wait.
    """
    if after_sign_in:
        return not _was_waited_for(runs, now) and not can_check_now(runs, now)
    return not can_check_now(runs, now, account.last_sign_in_at)


def _next_check(
    account: Account,
    runs: Sequence[CheckRun],
    now: datetime,
    answer: tuple[datetime, KeepAlive] | None,
    window: tuple[time, time],
    limited_until: datetime | None,
    session_saved: datetime | None,
) -> datetime | None:
    """When a check is due next if nothing else happens until then.

    The rules can only change their answer at a few moments, so asking them at each is enough.
    """
    account_id, last_sign_in = account.id, account.last_sign_in_at
    today = now.astimezone(_LOCAL).date()
    moments = [now, *(slot_for(account_id, today + timedelta(days=n), *window) for n in range(3))]
    moments += [_started(run) + _COOLDOWN for run in runs]
    moments += [_over(run) + wait for run in runs for wait in _RETRIES]
    if last_sign_in is not None:
        moments.append(last_sign_in + _COOLDOWN)
    if end := _hold_end(runs, now, answer):
        moments.append(end)
    if limited_until is not None:
        moments.append(limited_until)
    for moment in sorted(moment for moment in moments if moment >= now):
        held = _hold_end(runs, moment, answer) is not None
        if held:
            continue
        if _check_due(account, runs, moment, window, limited_until, session_saved):
            return moment
    return None


class Scheduler:
    """Starts checks and keep-alives when they are due, a few at a time."""

    def __init__(
        self,
        runner: Runner,
        repo: Repo,
        registry: Registry,
        clock: Callable[[], datetime],
        *,
        window: tuple[time, time],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``clock`` returns the time in UTC; ``window`` is in Bucharest time."""
        self._runner = runner
        self._repo = repo
        self._registry = registry
        self._clock = clock
        self._window = window
        self._sleep = sleep
        self._events = SafeLogger()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # When each account last had its turn, as a count, so that the rest go first.
        self._turns: dict[str, int] = {}
        self._turn = 0
        # When a keep-alive was last started, and the session it was started for.
        self._refreshed: dict[str, tuple[datetime, datetime | None]] = {}
        self._seen: dict[str, datetime | None] = {}
        # From when each refused run that is dated ahead counts, by its ID.
        self._redated: dict[str, datetime] = {}
        self._held: dict[str, datetime] = {}
        self._stopping = False

    async def run(self, stop: asyncio.Event) -> None:
        """Start what is due, every 30 seconds, until ``stop`` is set."""
        try:
            while not stop.is_set():
                self._start_due()
                await self._pause(stop)
        finally:
            await self._shut_down()
            self._runner.save_unsaved()

    def check_now(
        self, account_id: str, *, after_sign_in: bool = False, anyway: bool = False
    ) -> bool:
        """Start a check in the background if one may start now, and say whether it did.

        None starts while a refusal by the provider holds, unless the owner asks for it
        ``anyway``. ``after_sign_in`` is for a check nobody asked for. It lifts the cooldown
        only if the last run ended because the owner had to sign in, as nothing else would
        check the account until the next day.
        """
        if self._stopping or len(self._tasks) >= _AT_ONCE or self._busy(account_id):
            return False
        try:
            account = self._account(account_id)
            now = self._clock()
            if account is None or not self._may_check(account):
                return False
            runs = self._runs(account_id, now)
            if not anyway and self.held_until(account_id) is not None:
                return False
            # The check after a sign-in uses its session, so the login limit is nothing to it.
            if not after_sign_in and self.stopped_until(account_id) is not None:
                return False
            if _cooling_down(account, runs, now, after_sign_in=after_sign_in):
                return False
        except Exception as error:
            _log.error("could not start a check", exc_info=error)
            return False
        self._start(account, "check")
        return True

    def cooling_until(self, account_id: str) -> datetime | None:
        """Until when the owner has to wait before asking for a check, or ``None`` if not."""
        account, now = self._account(account_id), self._clock()
        if account is None:
            return None
        starts = [_started(run) for run in _sent(self._runs(account_id, now))]
        signed_in = account.last_sign_in_at
        if signed_in is not None and signed_in <= now + _AHEAD:
            starts.append(signed_in)
        end = max(starts) + _COOLDOWN if starts else now
        return end if end > now else None

    def stopped_until(self, account_id: str) -> datetime | None:
        """Until when no check is started on request because of the login limit, if at all."""
        now, limited = self._clock(), self._limited_until(account_id)
        runs = self._runs(account_id, now)
        if not _waits_for_limit(runs, now, limited, self._session_saved(account_id)):
            return None
        return max(moment for moment in (limited, self.cooling_until(account_id)) if moment)

    def held_until(self, account_id: str) -> datetime | None:
        """When the provider may be contacted again without being asked to, if it refused us."""
        now = self._clock()
        answer = _trusted(self._runner.answer(account_id), now)
        return _hold_end(self._runs(account_id, now), now, answer)

    def is_cooling_down(self, account_id: str) -> bool:
        """Whether the last check is too recent for one after a sign-in."""
        account, now = self._account(account_id), self._clock()
        if account is None:
            return False
        return _cooling_down(account, self._runs(account_id, now), now, after_sign_in=True)

    def next_check(self, account_id: str) -> datetime | None:
        """When the next check is expected, which is now if it is due.

        ``None`` if the account is paused or its provider is switched off.
        """
        account = self._account(account_id)
        if account is None or not self._may_check(account):
            return None
        now = self._clock()
        answer = _trusted(self._runner.answer(account_id), now)
        runs, until = self._runs(account_id, now), self._limited_until(account_id)
        saved = self._session_saved(account_id)
        return _next_check(account, runs, now, answer, self._window, until, saved)

    def _limited_until(self, account_id: str) -> datetime | None:
        """Asked for anew each time, as later sign-ins move it."""
        limit = self._runner.attempts.limit(account_id)
        return None if limit is None else limit.until

    def _session_saved(self, account_id: str) -> datetime | None:
        return self._repo.secret_updated_at(account_id, "session")

    def _account(self, account_id: str) -> Account | None:
        return next((a for a in self._repo.list_accounts() if a.id == account_id), None)

    def _may_check(self, account: Account) -> bool:
        return account.state not in PAUSED and self._registry.offers(account.connector)

    def _busy(self, account_id: str) -> bool:
        # The lock also covers what others do with the account, such as a sign-in.
        return account_id in self._tasks or self._runner.lock(account_id).locked()

    def _start_due(self) -> None:
        # No request: only what a full disk or a locked database held back.
        self._runner.save_unsaved(idle_only=True)
        try:
            accounts = self._repo.list_accounts()
        except Exception as error:
            _log.error("could not list the accounts", exc_info=error)
            return
        for account in sorted(accounts, key=lambda a: self._turns.get(a.id, 0)):
            if len(self._tasks) >= _AT_ONCE:
                return
            if self._busy(account.id) or self._holding(account.id):
                continue
            if action := self._due(account):
                self._start(account, action)

    def _holding(self, account_id: str) -> bool:
        until = self._held.get(account_id)
        # Further ahead than a whole hold means the clock was set back.
        return until is not None and timedelta() < until - self._clock() <= _HOLD

    def _due(self, account: Account) -> Action | None:
        if not self._registry.offers(account.connector):
            return None
        try:
            now = self._clock()
            interval = self._interval(account)
            saved = self._seen[account.id] = self._runner.session_saved(account.id)
            return next_action(
                account,
                self._runs(account.id, now),
                now,
                window=self._window,
                keep_alive=interval,
                last_session_save=saved,
                last_keep_alive=self._unrenewed_attempt(account.id, saved, now),
                last_answer=self._runner.answer(account.id),
                session_refused=interval is not None and self._runner.refused(account.id),
                limited_until=self._limited_until(account.id),
                retry_after=interval and self._runner.renewal_pause(account.id, interval),
            )
        except Exception as error:
            self._held[account.id] = self._clock() + _HOLD
            self._report("could not tell what is due", account, error)
            return None

    def _unrenewed_attempt(
        self, account_id: str, saved: datetime | None, now: datetime
    ) -> datetime | None:
        """The latest attempt that left this session as it was, also one before a restart."""
        started = self._refreshed.get(account_id)
        attempts = (
            # Also one that failed before it came to the renewal, which the runner knows not of.
            started[0] if started and started[1] == saved else None,
            self._runner.unrenewed_attempt(account_id),
        )
        believed = (m for m in attempts if m is not None and m <= now + CLOCK_SLACK)
        return max(believed, default=None)

    def _interval(self, account: Account) -> timedelta | None:
        return self._registry.get(account.connector).manifest.keep_alive

    def _runs(self, account_id: str, now: datetime) -> list[CheckRun]:
        """Enough of the latest runs to count every attempt the limits care about."""
        limit = _ENOUGH
        while True:
            runs = self._repo.list_runs(account_id, limit)
            believable = _believable(runs, now)
            # Runs from a wrong clock sort first and must not crowd out the others.
            if len(_sent(believable)) >= _ENOUGH or len(runs) < limit:
                return [self._dated(run, now) for run in believable]
            limit *= 4

    def _dated(self, run: CheckRun, now: datetime) -> CheckRun:
        """The run, or for a refusal from a clock that was ahead, one dated when first seen."""
        ahead = run.started_at > now + CLOCK_SLACK
        if run.category not in REFUSALS or not (ahead or run.id in self._redated):
            return run
        seen = self._redated[run.id] = min(self._redated.get(run.id, now), now)
        return replace(run, started_at=seen, finished_at=seen)

    def _start(self, account: Account, action: Action) -> None:
        self._turn += 1
        self._turns[account.id] = self._turn
        if action == "keep_alive":
            # Noted before it runs, so that one that fails early is not started at every look.
            self._refreshed[account.id] = self._clock(), self._seen.get(account.id)
        task = asyncio.create_task(self._perform(account, action))
        self._tasks[account.id] = task
        task.add_done_callback(lambda _: self._tasks.pop(account.id, None))

    async def _perform(self, account: Account, action: Action) -> None:
        try:
            if action == "check":
                await self._runner.check(account.id)
            else:
                await self._runner.keep_alive(account.id)
        except (AccountPausedError, ProviderOffError, NotFoundError):
            # Paused, switched off or deleted since it was found to be due.
            self._events.info("skipped", account=account.short_id, connector=account.connector)
        except Exception as error:
            self._held[account.id] = self._clock() + _HOLD
            self._report("a scheduled operation failed", account, error)

    def _report(self, message: str, account: Account, error: Exception) -> None:
        # The formatter writes the type and our own frames, never the message.
        _log.error(message, exc_info=error)
        self._events.info("scheduler_error", account=account.short_id, connector=account.connector)

    async def _pause(self, stop: asyncio.Event) -> None:
        waits = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(self._sleep_tick())]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()

    async def _sleep_tick(self) -> None:
        await self._sleep(_TICK.total_seconds())

    async def _shut_down(self) -> None:
        """Give what is running a moment to end, then cancel it and see it through."""
        self._stopping = True
        running = set(self._tasks.values())
        if not running:
            return
        timer = asyncio.ensure_future(self._sleep(_STOP_WAIT.total_seconds()))
        try:
            waiting: set[asyncio.Future[None]] = {timer, *running}
            while not timer.done() and any(not task.done() for task in running):
                _, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            for task in running:
                task.cancel()
            # A cancelled check still has to record itself and may be saving a new token.
            await asyncio.wait(running)
