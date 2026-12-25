"""One check of one account: get a session, fetch a snapshot, store the result.

A failed sign-in can lock the owner out of their account, so a check signs in at most once
and refreshes at most once, no more often than the limit that it shares with the sign-ins of
the owner, and an account that needs its owner is left alone. Since the
result of a sign-in can get lost, the account is marked as waiting for its owner before the
password is sent. There is one operation at a time per account. An account whose provider is
switched off is left alone too: nothing is recorded or changed until it is offered again.

A session whose connector declares a keep-alive is renewed before a check once it is older
than the interval. Every renewal is written down before the request, so that a restart does not
repeat it at once, and logged when its result changes, and else once a day.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum, auto

from bill_collector.attempts import Attempts, NotCountedError
from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.http import client_for
from bill_collector.connectors.registry import Registry
from bill_collector.domain.bills import LocationFacts
from bill_collector.logs import SafeLogger
from bill_collector.storage.repo import Account, AccountState, NotFoundError, Repo, RunOutcome
from bill_collector.vault import Vault, VaultError

_log = logging.getLogger(__name__)

_TIME_LIMIT = timedelta(minutes=5)
_GRACE = timedelta(seconds=10)
# The pause after the first renewal that met an outage; it doubles with each further one.
_FIRST_PAUSE = timedelta(minutes=5)
# A renewal that goes on as before is logged this seldom.
_REPEAT_NOTE = timedelta(days=1)
# A moment further ahead of the clock than this was written down while the clock was wrong.
CLOCK_SLACK = timedelta(seconds=30)
# A household has a handful of addresses and some dozens of bills a year. An answer far beyond
# that is not believed: storing and showing it would block the application.
_MOST_LOCATIONS = 200
_MOST_BILLS = 2000
# What SQLite cannot store, or would cut short.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
# Only the owner can get these accounts going again; trying anyway risks a lockout.
PAUSED = frozenset({AccountState.INVALID_CREDENTIALS, AccountState.ACTION_REQUIRED})


class AccountPausedError(RuntimeError):
    """The account waits for its owner, so it is not checked."""


class ProviderOffError(RuntimeError):
    """The provider of the account is not offered, so it is not checked."""


class Refresh(StrEnum):
    """How a keep-alive went, unless the provider or the way to it failed."""

    DONE = auto()
    SKIPPED = auto()
    # The provider no longer takes the session.
    REFUSED = auto()


type KeepAlive = Refresh | ErrorCategory


@dataclass(frozen=True, slots=True)
class _Renewal:
    """How the latest renewal of an account went, since this process started."""

    # ``None`` if it worked.
    problem: KeepAlive | None
    # When the session it left behind was saved, to tell whether another has come since.
    saved: datetime | None
    # How many in a row met an outage.
    outages: int
    logged: datetime


class _LoginLimitError(Exception):
    """A check would have to sign in, and that was done too often of late."""


class _UnclearLoginError(Exception):
    """The password was sent and what became of it is unclear."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error


@dataclass(frozen=True, slots=True)
class _Result:
    """What to record about a check. A ``state`` of ``None`` leaves the account as it is."""

    outcome: RunOutcome
    state: AccountState | None
    category: ErrorCategory | None = None
    bills: int = 0
    event: str = "check"


def category_of(error: ConnectorError) -> ErrorCategory:
    """What to make of an error of a connector. Only the application sets the login limit."""
    if error.category is ErrorCategory.LOGIN_LIMIT:
        return ErrorCategory.FORMAT_CHANGED
    return error.category


def _failed(category: ErrorCategory) -> _Result:
    states = {
        ErrorCategory.INVALID_CREDENTIALS: AccountState.INVALID_CREDENTIALS,
        ErrorCategory.ACTION_REQUIRED: AccountState.ACTION_REQUIRED,
    }
    return _Result(RunOutcome.FAILED, states.get(category, AccountState.FAILING), category)


# Our own fault, not the provider's, so it gets no category.
_VAULT_FAILED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_vault_error")
_INTERRUPTED = _Result(RunOutcome.INTERRUPTED, None)
_NOT_COUNTED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_count_error")
# Nothing was sent, so there is nothing new to say about the account.
_LIMITED = _Result(RunOutcome.FAILED, None, ErrorCategory.LOGIN_LIMIT)


def _unexpected(error: Exception) -> _Result:
    # The log formatter writes the type and our own frames, never the message.
    _log.error("unexpected error during a check", exc_info=error)
    return _failed(ErrorCategory.FORMAT_CHANGED)


def _unclear_login(error: Exception) -> _Result:
    """Keep the category, but do not send the password again without the owner."""
    if isinstance(error, VaultError):
        result = _VAULT_FAILED
    elif isinstance(error, ConnectorError):
        result = _failed(category_of(error))
    else:
        result = _unexpected(error)
    return replace(result, state=AccountState.ACTION_REQUIRED)


async def _finish_within(task: asyncio.Task[None], seconds: float) -> None:
    """Give a task time to end, however often we are cancelled meanwhile, then stop it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not task.done() and (left := deadline - loop.time()) > 0:
        # The caller is already cancelled and raises that again afterwards.
        with suppress(asyncio.CancelledError):
            await asyncio.wait({task}, timeout=left)
    task.cancel()
    while not task.done():
        with suppress(asyncio.CancelledError):
            await asyncio.wait({task})
    if not task.cancelled() and (error := task.exception()) is not None:
        # The formatter writes the type and our own frames, never the message.
        _log.error("a refresh that outlived a cancellation failed", exc_info=error)


def _texts(location: LocationFacts) -> Iterator[str | None]:
    """Every text of an address that would be stored."""
    yield location.provider_location_id
    yield location.label
    for bill in location.bills:
        yield bill.provider_bill_id
        yield bill.number
        yield bill.provider_status


def _require_storable(snapshot: Snapshot) -> None:
    """What every answer of every connector has to pass before any of it is stored."""
    bills = sum(len(location.bills) for location in snapshot.locations)
    if len(snapshot.locations) > _MOST_LOCATIONS or bills > _MOST_BILLS:
        raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "response_too_large")
    texts = (text for location in snapshot.locations for text in _texts(location))
    if any(text is not None and _UNSTORABLE.search(text) for text in texts):
        raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "bad_response")


def _needs_owner() -> ConnectorError:
    return ConnectorError(ErrorCategory.ACTION_REQUIRED, "sign_in_needed")


class Runner:
    """Checks accounts and keeps their sessions alive."""

    def __init__(
        self,
        repo: Repo,
        vault: Vault,
        registry: Registry,
        clock: Callable[[], datetime],
        attempts: Attempts,
        *,
        limit: timedelta = _TIME_LIMIT,
        grace: timedelta = _GRACE,
    ) -> None:
        """``clock`` returns the time in UTC; ``attempts`` counts every password sent.

        ``limit`` bounds a whole check.

        ``grace`` is how long a refresh that has started may still run after a cancellation.
        """
        self._repo = repo
        self._vault = vault
        self._registry = registry
        self._clock = clock
        self._attempts = attempts
        self._limit = limit.total_seconds()
        self._grace = grace.total_seconds()
        self._events = SafeLogger()
        self._locks: dict[str, asyncio.Lock] = {}
        self._renewals: dict[str, _Renewal] = {}

    @property
    def attempts(self) -> Attempts:
        """The count of passwords sent, for everybody else who sends one or waits for it."""
        return self._attempts

    def lock(self, account_id: str) -> asyncio.Lock:
        """The lock that every operation on this account holds."""
        return self._locks.setdefault(account_id, asyncio.Lock())

    def renewal_pause(self, account_id: str, interval: timedelta) -> timedelta:
        """How long to wait after a renewal that brought no new session.

        After a restart nothing is known about it, so the shortest pause.
        """
        last = self._renewals.get(account_id)
        if last is None:
            return min(_FIRST_PAUSE, interval)
        if not last.outages:
            return interval
        # Bounded, as the doubling would overflow during a long outage.
        return min(_FIRST_PAUSE * 2 ** min(last.outages - 1, 10), interval)

    def recover(self) -> int:
        """Close the runs a stopped process left open. Call once, before any check."""
        return self._repo.interrupt_open_runs(self._clock())

    @asynccontextmanager
    async def operation(self, account_id: str) -> AsyncIterator[tuple[Connector, Context]]:
        """The connector of an account and a context for it, with the account locked.

        For steps that the owner takes, so a paused account is not refused. Raises
        :class:`NotFoundError` for an unknown account and ``KeyError`` for an unknown or
        disabled connector.

        There is no time limit here, and the lock must never be held while waiting for a
        person: use one operation per sign-in step, each with a timeout.
        """
        async with self.lock(account_id):
            connector = self._registry.get(self._account(account_id).connector)
            async with self._context(account_id, connector) as ctx:
                yield connector, ctx

    async def check(self, account_id: str) -> RunOutcome:
        """Check one account and record how it went.

        Without a run or a request, raises :class:`ProviderOffError` if the provider of the
        account is switched off, and :class:`AccountPausedError` if it waits for its owner.
        """
        async with self.lock(account_id):
            account = self._account(account_id)
            connector = self._connector(account)
            if connector is None:
                raise ProviderOffError("the provider of the account is switched off")
            if account.state in PAUSED:
                raise AccountPausedError("the account waits for its owner")
            started = self._clock()
            run_id = self._repo.start_run(account_id, started)
            # What the check decided counts even if closing the client then fails.
            decided: list[_Result] = []
            try:
                await self._bounded_check(account, connector, decided)
            except asyncio.CancelledError:
                # Shutting down says nothing about the account, so its state goes back.
                interrupted = replace(_INTERRUPTED, state=account.state)
                self._record_cancelled(account, run_id, started, (decided or [interrupted])[0])
                raise
            except TimeoutError:
                decided.append(_failed(ErrorCategory.PROVIDER_UNAVAILABLE))
            except Exception as error:
                decided.append(_unexpected(error))
            self._record(account, run_id, started, decided[0])
            return decided[0].outcome

    async def keep_alive(self, account_id: str) -> KeepAlive:
        """Refresh the stored session, do nothing else, and say how it went."""
        async with self.lock(account_id):
            account = self._account(account_id)
            connector = self._connector(account)
            if account.state in PAUSED or connector is None:
                return Refresh.SKIPPED
            # The account may be deleted while it is being refreshed.
            with suppress(NotFoundError):
                return await self._keep_alive(account, connector)
            return Refresh.SKIPPED

    async def _keep_alive(self, account: Account, connector: Connector) -> KeepAlive:
        try:
            refreshed = await self._refresh_stored(account, connector)
        except SessionExpired:
            # Without a person the others simply sign in again at the next check.
            if connector.manifest.interactive_login:
                self._repo.set_state(account.id, AccountState.ACTION_REQUIRED)
            return Refresh.REFUSED
        except ConnectorError as error:
            return category_of(error)
        except TimeoutError:
            return ErrorCategory.PROVIDER_UNAVAILABLE
        except NotFoundError:
            raise
        except Exception as error:
            _log.error("unexpected error during keep-alive", exc_info=error)
            return ErrorCategory.FORMAT_CHANGED
        return Refresh.DONE if refreshed else Refresh.SKIPPED

    def _account(self, account_id: str) -> Account:
        for account in self._repo.list_accounts():
            if account.id == account_id:
                return account
        raise NotFoundError("no such account")

    def _connector(self, account: Account) -> Connector | None:
        try:
            return self._registry.get(account.connector)
        except KeyError:
            return None

    @asynccontextmanager
    async def _context(self, account_id: str, connector: Connector) -> AsyncIterator[Context]:
        def save_session(session: Session) -> None:
            self._vault.store(account_id, "session", session)

        # A client keeps cookies, so none is shared or reused.
        async with client_for(connector) as http:
            yield Context(http=http, log=self._events, now=self._clock, save_session=save_session)

    async def _bounded_check(
        self, account: Account, connector: Connector, decided: list[_Result]
    ) -> None:
        async with asyncio.timeout(self._limit):
            async with self._context(account.id, connector) as ctx:
                decided.append(await self._attempt(account, connector, ctx))

    async def _attempt(self, account: Account, connector: Connector, ctx: Context) -> _Result:
        """Fetch and store, turning every failure into what to record."""
        try:
            snapshot = await self._fetch(account, connector, ctx)
            return self._store(account.id, connector, snapshot)
        except ConnectorError as error:
            return _failed(category_of(error))
        except _LoginLimitError:
            return _LIMITED
        except SessionExpired:
            # A new session that never works may mean the password was not accepted.
            return _failed(ErrorCategory.ACTION_REQUIRED)
        except _UnclearLoginError as unclear:
            return _unclear_login(unclear.error)
        except VaultError:
            return _VAULT_FAILED
        except NotCountedError:
            return _NOT_COUNTED
        except TimeoutError:
            return _failed(ErrorCategory.PROVIDER_UNAVAILABLE)
        except Exception as error:
            return _unexpected(error)

    async def _fetch(self, account: Account, connector: Connector, ctx: Context) -> Snapshot:
        session = self._vault.load(account.id, "session")
        signed_in = session is None
        renewed_first = False
        if session is None:
            session = await self._login(account, connector, ctx)
        elif self._outdated(account.id, connector):
            try:
                session = await self._renew_kept(account, connector, ctx, session)
            except SessionExpired:
                raise _needs_owner() from None
            renewed_first = True
        try:
            return await connector.fetch(ctx, session)
        except SessionExpired:
            pass
        # A session that was just renewed is not renewed again.
        if not renewed_first:
            try:
                # The fetch may have replaced the token before it failed.
                latest = self._vault.load(account.id, "session") or session
                if connector.manifest.keep_alive is None:
                    renewed = await self._renew(connector, ctx, latest)
                else:
                    renewed = await self._renew_kept(account, connector, ctx, latest)
                return await connector.fetch(ctx, renewed)
            except SessionExpired:
                if signed_in:
                    raise
        return await connector.fetch(ctx, await self._login(account, connector, ctx))

    def _outdated(self, account_id: str, connector: Connector) -> bool:
        """Whether a session that is kept alive is due for renewal."""
        interval = connector.manifest.keep_alive
        if interval is None:
            return False
        now, saved = self._clock(), self._repo.secret_updated_at(account_id, "session")
        return saved is None or saved > now + CLOCK_SLACK or now - saved >= interval

    async def _login(self, account: Account, connector: Connector, ctx: Context) -> Session:
        """Sign in with the stored credentials, unless that takes a person."""
        if connector.manifest.interactive_login:
            raise _needs_owner()
        credentials = self._vault.load(account.id, "credentials")
        if credentials is None:
            raise _needs_owner()
        # Before the account is touched: if nothing is sent, it stays as it was.
        if self._attempts.limit(account.id) is not None:
            raise _LoginLimitError
        # Written down before the password is sent, so that a kill in between still counts it.
        self._attempts.add(account.id)
        # Committed first: if the result gets lost, the password is not sent again.
        self._repo.set_state(account.id, AccountState.ACTION_REQUIRED)
        try:
            session = await self._send_password(account.id, connector, ctx, credentials)
        except ConnectorError as error:
            if category_of(error) is ErrorCategory.FORMAT_CHANGED:
                raise _UnclearLoginError(error) from None
            raise
        except TimeoutError:
            raise
        except Exception as error:
            raise _UnclearLoginError(error) from None
        if isinstance(session, Challenge):
            raise _needs_owner()
        try:
            ctx.save_session(session)
        except Exception as error:
            # Signing in again at the next try would send the password by itself.
            raise _UnclearLoginError(error) from None
        # The sign-in is on record now, so a kill from here on must not pause the account.
        self._repo.set_state(account.id, account.state)
        return session

    async def _send_password(
        self, account_id: str, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session | Challenge:
        """Sign in once, after it was counted, and note how it went."""
        try:
            result = await connector.login(ctx, credentials)
        except BaseException:
            self._attempts.fail(account_id)
            raise
        if not isinstance(result, Challenge):
            self._attempts.succeed(account_id)
        return result

    def _store(self, account_id: str, connector: Connector, snapshot: Snapshot) -> _Result:
        _require_storable(snapshot)
        unique = connector.manifest.unique_bill_ids
        self._repo.save_locations(
            account_id, snapshot.locations, self._clock(), unique_bill_ids=unique
        )
        bills = sum(len(location.bills) for location in snapshot.locations)
        # No address at all is more likely the provider's trouble, or ours, than the truth.
        if not snapshot.locations or not snapshot.complete:
            return _Result(RunOutcome.PARTIAL, AccountState.FAILING, bills=bills)
        return _Result(RunOutcome.OK, AccountState.OK, bills=bills)

    async def _refresh_stored(self, account: Account, connector: Connector) -> bool:
        """Refresh the session if there is one, and say whether there was."""
        session = self._vault.load(account.id, "session")
        if session is None:
            return False
        async with asyncio.timeout(self._limit), self._context(account.id, connector) as ctx:
            await self._renew_kept(account, connector, ctx, session)
        return True

    async def _renew_kept(
        self, account: Account, connector: Connector, ctx: Context, session: Session
    ) -> Session:
        """Renew a session that is kept alive, and keep track of how that went."""
        # Before the request, so that a process that stops now does not repeat it at once.
        self._repo.note_renewal(account.id, self._clock())
        try:
            renewed = await self._renew(connector, ctx, session)
        except NotFoundError:
            raise
        except SessionExpired:
            self._note_renewal(account, Refresh.REFUSED)
            raise
        except ConnectorError as error:
            self._note_renewal(account, category_of(error))
            raise
        except (TimeoutError, asyncio.CancelledError):
            # The time limit arrives here as a cancellation.
            self._note_renewal(account, ErrorCategory.PROVIDER_UNAVAILABLE)
            raise
        except Exception:
            self._note_renewal(account, ErrorCategory.FORMAT_CHANGED)
            raise
        self._note_renewal(account, None)
        return renewed

    def _note_renewal(self, account: Account, problem: KeepAlive | None) -> None:
        # Deleted while it was being renewed: there is nothing left to tell about.
        if all(other.id != account.id for other in self._repo.list_accounts()):
            return
        now, last = self._clock(), self._renewals.get(account.id)
        saved = self._repo.secret_updated_at(account.id, "session")
        outages = 0
        if problem is ErrorCategory.PROVIDER_UNAVAILABLE:
            # A session saved since the last one, such as by a sign-in, starts the count anew.
            outages = 1 + (last.outages if last and last.saved == saved else 0)
        same = last is not None and last.problem == problem
        if last is not None and same and timedelta() <= now - last.logged < _REPEAT_NOTE:
            self._renewals[account.id] = replace(last, saved=saved, outages=outages)
            return
        self._renewals[account.id] = _Renewal(problem, saved, outages, now)
        if problem is None:
            recovered = last is not None and last.problem is not None
            self._note("keep_alive_recovered" if recovered else "keep_alive_ok", account)
        elif problem is Refresh.REFUSED:
            self._note("keep_alive_expired", account)
        else:
            self._note("keep_alive_failed", account, category=problem)

    async def _renew(self, connector: Connector, ctx: Context, session: Session) -> Session:
        """Refresh and save, seeing it through if cancelled: the old token may be spent."""
        renewed: list[Session] = []

        async def refresh_and_save() -> None:
            renewed.append(await connector.refresh(ctx, session))
            ctx.save_session(renewed[0])

        task = asyncio.create_task(refresh_and_save())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await _finish_within(task, self._grace)
            raise
        return renewed[0]

    def _record_cancelled(
        self, account: Account, run_id: str, started: datetime, result: _Result
    ) -> None:
        try:
            self._record(account, run_id, started, result)
        except Exception as error:
            # The caller re-raises the cancellation, which this must not replace.
            _log.error("could not record an interrupted check", exc_info=error)

    def _record(self, account: Account, run_id: str, started: datetime, result: _Result) -> None:
        now = self._clock()
        try:
            self._repo.finish_run(
                run_id, result.outcome, result.category, result.bills, now, state=result.state
            )
        except NotFoundError:
            self._set_state_of_closed(account.id, result.state)
        self._note(
            result.event,
            account,
            outcome=result.outcome,
            category=result.category,
            bills=result.bills,
            duration_ms=int((now - started).total_seconds() * 1000),
        )

    def _set_state_of_closed(self, account_id: str, state: AccountState | None) -> None:
        """The run was closed already, or deleted along with its account."""
        if state is not None:
            with suppress(NotFoundError):
                self._repo.set_state(account_id, state)

    def _note(self, event: str, account: Account, **fields: object) -> None:
        present = {name: value for name, value in fields.items() if value is not None}
        self._events.info(event, account=account.short_id, connector=account.connector, **present)
