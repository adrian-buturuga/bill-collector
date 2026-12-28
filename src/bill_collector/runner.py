"""One check of one account: get a session, fetch a snapshot, store the result.

A failed sign-in can lock the owner out of their account, so a check signs in at most once
and refreshes at most once, no more often than the limit that it shares with the sign-ins of
the owner, and an account that needs its owner is left alone. Since the
result of a sign-in can get lost, the account is marked as waiting for its owner before the
password is sent. There is one operation at a time per account. An account whose provider is
switched off is left alone too: nothing is recorded or changed until it is offered again.

A session whose connector declares a keep-alive is renewed before a check once it is older
than the interval. Every renewal is written down before the request and again with its result, so
that a restart does not repeat it at once and keeps the pause, and logged when its result
changes, and else once a day. These notes are best effort and decide nothing about how a renewal
went. A renewed session that cannot be saved is held in memory and used from there, because the
one before it is spent.

Why the latest check or renewal stopped is kept as fixed keys, until one succeeds.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum, auto
from functools import partial
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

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
from bill_collector.storage.repo import (
    Account,
    AccountState,
    LocationRefusedError,
    NotFoundError,
    Repo,
    RunOutcome,
    Stopped,
    is_service_id,
)
from bill_collector.vault import Vault, VaultError

_log = logging.getLogger(__name__)

_TIME_LIMIT = timedelta(minutes=5)
_GRACE = timedelta(seconds=10)
# The pause after the first renewal that met an outage; it doubles with each further one.
_FIRST_PAUSE = timedelta(minutes=5)
# Between the attempts to save a renewed session. SQLite itself lets each attempt wait about
# 5 seconds for a lock, so together they can outlast the grace after a cancellation; they are
# left out then, as :meth:`Runner.save_unsaved` follows.
_SAVE_WAITS = (timedelta(seconds=0.2), timedelta(seconds=1), timedelta(seconds=3))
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
    # The new session could not be saved: our own fault, not the provider's.
    UNSAVED = auto()


type KeepAlive = Refresh | ErrorCategory


def _result_of(text: str | None) -> KeepAlive | None:
    if text is None:
        return None
    return Refresh(text) if text in {item.value for item in Refresh} else ErrorCategory(text)


def _moment(text: str | None) -> datetime | None:
    if text is None:
        return None
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError("a moment without a time zone")
    return moment


@dataclass(frozen=True, slots=True)
class _Renewal:
    """What is noted about the latest renewal of an account, also across restarts."""

    # When it was attempted.
    at: datetime
    # ``None`` while the request is out, or if the process stopped during it.
    result: KeepAlive | None = None
    answered: datetime | None = None
    # How many in a row met an outage.
    outages: int = 0
    # When the session that was to be renewed had been saved, to tell whether another has come
    # since. Times are not compared, as the clock may have been wrong at either.
    session: datetime | None = None
    # The result that was last logged, and when.
    told: KeepAlive | None = None
    logged: datetime | None = None

    def encode(self) -> bytes:
        times = {"at": self.at, "answered": self.answered, "session": self.session}
        values: dict[str, object] = {
            name: None if value is None else value.isoformat()
            for name, value in {**times, "logged": self.logged}.items()
        }
        values |= {"result": self.result, "told": self.told, "outages": self.outages}
        return json.dumps(values).encode()

    @classmethod
    def decode(cls, stored: bytes) -> "_Renewal":
        """Raise ``ValueError``, ``TypeError`` or ``KeyError`` for what cannot be read."""
        values = json.loads(stored)
        at, outages = _moment(values["at"]), values["outages"]
        if at is None or not isinstance(outages, int) or outages < 0:
            raise ValueError("not a note about a renewal")
        return cls(
            at=at,
            result=_result_of(values["result"]),
            answered=_moment(values["answered"]),
            outages=outages,
            session=_moment(values["session"]),
            told=_result_of(values["told"]),
            logged=_moment(values["logged"]),
        )


@dataclass(frozen=True, slots=True)
class _Unsaved:
    """A renewed session that could not be saved, and when it was obtained."""

    session: Session = field(repr=False)
    at: datetime


class _UnsavedError(Exception):
    """A session that is kept alive could not be saved."""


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
    stopped: Stopped | None = None


def category_of(error: ConnectorError) -> ErrorCategory:
    """What to make of an error of a connector. Only the application sets the login limit."""
    if error.category is ErrorCategory.LOGIN_LIMIT:
        return ErrorCategory.FORMAT_CHANGED
    return error.category


def _failed(
    category: ErrorCategory, detail: str | None = None, holder: str | None = None
) -> _Result:
    states = {
        ErrorCategory.INVALID_CREDENTIALS: AccountState.INVALID_CREDENTIALS,
        ErrorCategory.ACTION_REQUIRED: AccountState.ACTION_REQUIRED,
    }
    stopped = None if detail is None else Stopped(category, detail, holder)
    state = states.get(category, AccountState.FAILING)
    return _Result(RunOutcome.FAILED, state, category, stopped=stopped)


# Our own fault, not the provider's, so it gets no category.
_VAULT_FAILED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_vault_error")
_SAVE_FAILED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_save_error")
_INTERRUPTED = _Result(RunOutcome.INTERRUPTED, None)
_NOT_COUNTED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_count_error")
# Nothing was sent, so there is nothing new to say about the account.
_LIMITED = _Result(RunOutcome.FAILED, None, ErrorCategory.LOGIN_LIMIT)


def _unexpected(error: Exception) -> _Result:
    # The log formatter writes the type and our own frames, never the message.
    _log.error("unexpected error during a check", exc_info=error)
    return _failed(ErrorCategory.FORMAT_CHANGED)


def _database_failed(error: Exception) -> _Result:
    # A locked or full database says nothing about what the provider answered.
    _log.error("the database failed during a check", exc_info=error)
    return _SAVE_FAILED


def _unclear_login(error: Exception) -> _Result:
    """Keep the category, but do not send the password again without the owner."""
    if isinstance(error, VaultError):
        result = _VAULT_FAILED
    elif isinstance(error, _UnsavedError):
        result = _SAVE_FAILED
    elif isinstance(error, SQLAlchemyError):
        result = _database_failed(error)
    elif isinstance(error, ConnectorError):
        result = _failed(category_of(error), error.detail_key)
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


async def _told(work: Coroutine[Any, Any, None], tell: Callable[[KeepAlive], None]) -> None:
    """Do a renewal and tell how it went, unless the account is gone."""
    try:
        await work
    except NotFoundError:
        raise
    except SessionExpired:
        tell(Refresh.REFUSED)
        raise
    except _UnsavedError:
        tell(Refresh.UNSAVED)
        raise
    except ConnectorError as error:
        tell(category_of(error))
        raise
    except (TimeoutError, asyncio.CancelledError):
        tell(ErrorCategory.PROVIDER_UNAVAILABLE)
        raise
    except Exception:
        tell(ErrorCategory.FORMAT_CHANGED)
        raise
    tell(Refresh.DONE)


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


def _require_one_service(snapshot: Snapshot) -> None:
    """For a connector with unique locations; anything else is a mistake of the connector."""
    named = {location.provider_location_id for location in snapshot.locations}
    if not is_service_id(snapshot.service) or not named <= {snapshot.service}:
        raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "bad_response")


def _needs_owner(detail: str = "sign_in_needed") -> ConnectorError:
    return ConnectorError(ErrorCategory.ACTION_REQUIRED, detail)


def _refused_renewal(connector: Connector) -> ConnectorError:
    """For a session that no longer works where only the owner can sign in."""
    kept = connector.manifest.keep_alive is not None
    return _needs_owner("renewal_refused" if kept else "sign_in_needed")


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
        save_waits: tuple[timedelta, ...] = _SAVE_WAITS,
    ) -> None:
        """``clock`` returns the time in UTC; ``attempts`` counts every password sent.

        ``limit`` bounds a whole check.

        ``grace`` is how long a refresh that has started may still run after a cancellation, and
        ``save_waits`` are the pauses before each further attempt to save a renewed session.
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
        self._save_waits = tuple(wait.total_seconds() for wait in save_waits)
        # As noted last; also where the notes cannot be written.
        # ``None`` for a note that cannot be made sense of.
        self._renewals: dict[str, _Renewal | None] = {}
        self._unsaved: dict[str, _Unsaved] = {}

    @property
    def attempts(self) -> Attempts:
        """The count of passwords sent, for everybody else who sends one or waits for it."""
        return self._attempts

    def lock(self, account_id: str) -> asyncio.Lock:
        """The lock that every operation on this account holds."""
        return self._locks.setdefault(account_id, asyncio.Lock())

    def renewal_pause(self, account_id: str, interval: timedelta) -> timedelta:
        """How long to wait after a renewal that brought no new session.

        The shortest pause if nothing is known about it, or no result.
        """
        last = self._renewal(account_id)
        if last is None:
            return min(_FIRST_PAUSE, interval)
        outages = last.outages if last.result is not None else max(last.outages, 1)
        if not outages:
            return interval
        # Bounded, as the doubling would overflow during a long outage.
        return min(_FIRST_PAUSE * 2 ** min(outages - 1, 10), interval)

    def last_attempt(self, account_id: str) -> datetime | None:
        """When a renewal of the session was last attempted, if ever."""
        last = self._renewal(account_id)
        return None if last is None else last.at

    def unrenewed_attempt(self, account_id: str) -> datetime | None:
        """When the latest attempt was made, if it left the session in use as it was."""
        last = self._renewal(account_id)
        if last is None or last.result is Refresh.DONE:
            return None
        return last.at if last.session == self.session_saved(account_id) else None

    def answer(self, account_id: str) -> tuple[datetime, KeepAlive] | None:
        """When the latest renewal ended and how, if it did."""
        last = self._renewal(account_id)
        if last is None or last.result is None or last.answered is None:
            return None
        now, answered = self._clock(), last.answered
        if answered > now + CLOCK_SLACK:
            # Dated by a clock that was ahead. From now on it counts from here, so that what it
            # holds back ends.
            answered = now
            self._keep(account_id, replace(last, answered=now))
        return answered, last.result

    def refused(self, account_id: str) -> bool:
        """Whether the provider refused to renew the very session that is in use now."""
        last = self._renewal(account_id)
        if last is None or last.result is not Refresh.REFUSED:
            return False
        return last.session == self.session_saved(account_id)

    def session_saved(self, account_id: str) -> datetime | None:
        """When the session in use was obtained, whether or not it could be saved."""
        held = self._unsaved.get(account_id)
        return held.at if held else self._repo.secret_updated_at(account_id, "session")

    def drop_unsaved(self, account_id: str) -> None:
        """Forget a session held in memory: the owner signed in or deleted the account."""
        self._unsaved.pop(account_id, None)

    def save_unsaved(self, *, idle_only: bool = False) -> None:
        """Try to save every session held in memory.

        ``idle_only`` is for while the application runs: an account that something is being done
        with is left to that. Without it the process ends, so this is the last try.
        """
        for account_id in list(self._unsaved):
            if idle_only and self.lock(account_id).locked():
                continue
            try:
                self._save_held(account_id)
            except NotFoundError:
                pass
            except Exception as error:
                # While running, it was logged when it happened and is tried again.
                if not idle_only:
                    _log.error("a renewed session could not be saved and is lost", exc_info=error)

    def _renewal(self, account_id: str) -> _Renewal | None:
        if account_id in self._renewals:
            return self._renewals[account_id]
        try:
            stored = self._repo.load_renewal(account_id)
        except Exception as error:
            _log.warning("could not read the note about a renewal", exc_info=error)
            return None
        if stored is None:
            return None
        try:
            found = _Renewal.decode(stored)
        except Exception as error:
            # It will not read any better next time.
            _log.warning("cannot make sense of the note about a renewal", exc_info=error)
            found = None
        self._renewals[account_id] = found
        return found

    def _keep(self, account_id: str, note: _Renewal) -> bool:
        """Note it as well as that works; ``False`` if the account is gone."""
        self._renewals[account_id] = note
        try:
            self._repo.save_renewal(account_id, note.encode())
        except NotFoundError:
            return False
        except Exception as error:
            _log.warning("could not note a renewal", exc_info=error)
        return True

    def _save_held(self, account_id: str) -> None:
        held = self._unsaved.get(account_id)
        if held is None:
            return
        try:
            self._vault.store(account_id, "session", held.session, at=held.at)
        except NotFoundError:
            self.drop_unsaved(account_id)
            raise
        except Exception as error:
            raise _UnsavedError from error
        self.drop_unsaved(account_id)

    async def _save_again(self, account_id: str, given_up: asyncio.Event, error: Exception) -> None:
        """Save the held session, trying a few times unless nobody waits for it any more.

        Raises the error of the last attempt, which is ``error`` if there is none here.
        """
        for wait in self._save_waits:
            with suppress(TimeoutError):
                async with asyncio.timeout(wait):
                    await given_up.wait()
            if given_up.is_set():
                break
            try:
                self._save_held(account_id)
                return
            except _UnsavedError as again:
                _log.warning("could not save a renewed session", exc_info=again)
                error = again
        raise error

    def _load_session(self, account_id: str) -> Session | None:
        """The session to use: one that is held in memory goes before the stored one."""
        held = self._unsaved.get(account_id)
        if held is None:
            return self._vault.load(account_id, "session")
        try:
            self._save_held(account_id)
        except NotFoundError:
            raise
        except Exception as error:
            _log.warning("could not save a renewed session", exc_info=error)
        return held.session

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
        except _UnsavedError:
            return Refresh.UNSAVED
        except SessionExpired:
            # Without a person the others sign in with the stored password at the next check.
            if connector.manifest.interactive_login:
                why = Stopped(ErrorCategory.ACTION_REQUIRED, "renewal_refused")
                self._repo.set_state(account.id, AccountState.ACTION_REQUIRED, stopped=why)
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
            try:
                self._vault.store(account_id, "session", session)
            except NotFoundError:
                raise
            except Exception as error:
                if connector.manifest.keep_alive is None:
                    raise
                # The one before may be spent, so this one must not get lost.
                self._unsaved[account_id] = _Unsaved(session, self._clock())
                raise _UnsavedError from error
            self.drop_unsaved(account_id)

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
            return _failed(category_of(error), error.detail_key)
        except _LoginLimitError:
            return _LIMITED
        except SessionExpired:
            # A new session that never works may mean the password was not accepted.
            return _failed(ErrorCategory.ACTION_REQUIRED)
        except _UnclearLoginError as unclear:
            return _unclear_login(unclear.error)
        except VaultError:
            return _VAULT_FAILED
        except (_UnsavedError, SQLAlchemyError) as error:
            return _database_failed(error) if isinstance(error, SQLAlchemyError) else _SAVE_FAILED
        except NotCountedError:
            return _NOT_COUNTED
        except TimeoutError:
            return _failed(ErrorCategory.PROVIDER_UNAVAILABLE)
        except Exception as error:
            return _unexpected(error)

    async def _fetch(self, account: Account, connector: Connector, ctx: Context) -> Snapshot:
        session = self._load_session(account.id)
        signed_in = session is None
        renewed_first = False
        if session is None:
            session = await self._login(account, connector, ctx)
        elif self._outdated(account.id, connector):
            session, signed_in = await self._renew_first(account, connector, ctx, session)
            renewed_first = True
        try:
            return await connector.fetch(ctx, session)
        except SessionExpired:
            # Signed in a moment ago, after a refused renewal: a check does that only once.
            if signed_in and renewed_first:
                raise
        # A session that was just renewed is not renewed again.
        if not renewed_first:
            try:
                # The fetch may have replaced the token before it failed.
                latest = self._load_session(account.id) or session
                if connector.manifest.keep_alive is None:
                    renewed = await self._renew(account.id, connector, ctx, latest)
                else:
                    renewed = await self._renew_kept(account, connector, ctx, latest)
                return await connector.fetch(ctx, renewed)
            except SessionExpired:
                if signed_in:
                    raise
                if connector.manifest.interactive_login:
                    raise _refused_renewal(connector) from None
        return await connector.fetch(ctx, await self._login(account, connector, ctx))

    async def _renew_first(
        self, account: Account, connector: Connector, ctx: Context, session: Session
    ) -> tuple[Session, bool]:
        """The session to fetch with in place of an old one, and whether it was signed in."""
        try:
            return await self._renew_kept(account, connector, ctx, session), False
        except SessionExpired:
            if connector.manifest.interactive_login:
                # Only the owner can help, so nothing more is sent.
                raise _refused_renewal(connector) from None
        return await self._login(account, connector, ctx), True

    def _outdated(self, account_id: str, connector: Connector) -> bool:
        """Whether a session that is kept alive is due for renewal."""
        interval = connector.manifest.keep_alive
        if interval is None:
            return False
        now, saved = self._clock(), self.session_saved(account_id)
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
        unique = connector.manifest.unique_locations
        if unique:
            _require_one_service(snapshot)
        others = snapshot.other_accounts
        if others is not None and (
            len(others) > _MOST_LOCATIONS or not all(map(is_service_id, others))
        ):
            others = None
        try:
            self._repo.save_locations(
                account_id,
                snapshot.locations,
                self._clock(),
                unique_bill_ids=connector.manifest.unique_bill_ids,
                unique_locations=unique,
                service=snapshot.service,
                other_accounts=others,
            )
        except LocationRefusedError as refused:
            detail = "service_changed" if refused.changed else "service_taken"
            return _failed(ErrorCategory.ACTION_REQUIRED, detail, refused.holder)
        bills = sum(len(location.bills) for location in snapshot.locations)
        # No address at all is more likely the provider's trouble, or ours, than the truth.
        if not snapshot.locations or not snapshot.complete:
            return _Result(RunOutcome.PARTIAL, AccountState.FAILING, bills=bills)
        return _Result(RunOutcome.OK, AccountState.OK, bills=bills)

    async def _refresh_stored(self, account: Account, connector: Connector) -> bool:
        """Refresh the session if there is one, and say whether there was."""
        session = self._load_session(account.id)
        if session is None:
            return False
        async with asyncio.timeout(self._limit), self._context(account.id, connector) as ctx:
            await self._renew_kept(account, connector, ctx, session)
        return True

    async def _renew_kept(
        self, account: Account, connector: Connector, ctx: Context, session: Session
    ) -> Session:
        """Renew a session that is kept alive, and note how that went."""
        # Before the request, so that a process that stops now does not repeat it at once.
        now, last = self._clock(), self._renewal(account.id)
        try:
            saved = self.session_saved(account.id)
        except Exception as error:
            _log.warning("could not tell when a session was saved", exc_info=error)
            saved = None
        # A session saved since the last attempt, such as by a sign-in, starts the count anew.
        outages = last.outages if last and last.session == saved else 0
        note = replace(
            last or _Renewal(now),
            at=now,
            result=None,
            answered=None,
            outages=outages,
            session=saved,
        )
        self._keep(account.id, note)
        done = partial(self._note_renewal, account)
        return await self._renew(account.id, connector, ctx, session, done)

    def _note_renewal(self, account: Account, result: KeepAlive) -> None:
        now = self._clock()
        last = self._renewal(account.id) or _Renewal(now)
        outages = last.outages + 1 if result is ErrorCategory.PROVIDER_UNAVAILABLE else 0
        note = replace(last, result=result, answered=now, outages=outages)
        tell = (
            result != last.told
            or last.logged is None
            or not timedelta() <= now - last.logged < _REPEAT_NOTE
        )
        if tell:
            note = replace(note, told=result, logged=now)
        # Deleted while it was being renewed: there is nothing left to tell about.
        if not self._keep(account.id, note) or not tell:
            return
        if result is Refresh.DONE:
            recovered = last.told not in (None, Refresh.DONE)
            self._note("keep_alive_recovered" if recovered else "keep_alive_ok", account)
        elif result is Refresh.REFUSED:
            self._note("keep_alive_expired", account)
        elif result is Refresh.UNSAVED:
            self._note("keep_alive_unsaved", account)
        else:
            self._note("keep_alive_failed", account, category=result)

    async def _renew(
        self,
        account_id: str,
        connector: Connector,
        ctx: Context,
        session: Session,
        done: Callable[[KeepAlive], None] | None = None,
    ) -> Session:
        """Refresh and save, seeing it through if cancelled: the old token may be spent.

        ``done`` is told how it went, whether or not somebody still waits for it.
        """
        renewed: list[Session] = []
        given_up = asyncio.Event()

        async def refresh_and_save() -> None:
            before = self._unsaved.get(account_id)
            try:
                renewed.append(await connector.refresh(ctx, session))
                ctx.save_session(renewed[0])
            except Exception as error:
                held = self._unsaved.get(account_id)
                if held is None or held is before:
                    raise
                await self._save_again(account_id, given_up, error)
                renewed[:] = [held.session]

        work = refresh_and_save()
        task = asyncio.create_task(_told(work, done) if done else work)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            given_up.set()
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
                run_id,
                result.outcome,
                result.category,
                result.bills,
                now,
                state=result.state,
                stopped=result.stopped,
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
