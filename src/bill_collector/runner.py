"""One check of one account: get a session, fetch a snapshot, store the result.

A failed sign-in can lock the owner out of their account, so a check signs in at most once
and refreshes at most once, and an account that needs its owner is left alone. There is one
operation at a time per account.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    ErrorCategory,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.http import client_for
from bill_collector.connectors.registry import Registry
from bill_collector.logs import SafeLogger
from bill_collector.storage.repo import Account, AccountState, NotFoundError, Repo, RunOutcome
from bill_collector.vault import Vault, VaultError

_log = logging.getLogger(__name__)

_TIME_LIMIT = timedelta(minutes=5)
# Only the owner can get these accounts going again; trying anyway risks a lockout.
_PAUSED = frozenset({AccountState.INVALID_CREDENTIALS, AccountState.ACTION_REQUIRED})


class AccountPausedError(RuntimeError):
    """The account waits for its owner, so it is not checked."""


@dataclass(frozen=True, slots=True)
class _Result:
    """What to record about a check. A ``state`` of ``None`` leaves the account as it is."""

    outcome: RunOutcome
    state: AccountState | None
    category: ErrorCategory | None = None
    bills: int = 0
    event: str = "check"


def _failed(category: ErrorCategory) -> _Result:
    states = {
        ErrorCategory.INVALID_CREDENTIALS: AccountState.INVALID_CREDENTIALS,
        ErrorCategory.ACTION_REQUIRED: AccountState.ACTION_REQUIRED,
    }
    return _Result(RunOutcome.FAILED, states.get(category, AccountState.FAILING), category)


# Our own fault, not the provider's, so it gets no category.
_VAULT_FAILED = _Result(RunOutcome.FAILED, AccountState.FAILING, event="check_vault_error")
_INTERRUPTED = _Result(RunOutcome.INTERRUPTED, None)


def _unexpected(error: Exception) -> _Result:
    # The log formatter writes the type and our own frames, never the message.
    _log.error("unexpected error during a check", exc_info=error)
    return _failed(ErrorCategory.FORMAT_CHANGED)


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
        *,
        limit: timedelta = _TIME_LIMIT,
    ) -> None:
        """``clock`` returns the time in UTC; ``limit`` bounds a whole check."""
        self._repo = repo
        self._vault = vault
        self._registry = registry
        self._clock = clock
        self._limit = limit.total_seconds()
        self._events = SafeLogger()
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, account_id: str) -> asyncio.Lock:
        """The lock that every operation on this account holds."""
        return self._locks.setdefault(account_id, asyncio.Lock())

    def recover(self) -> int:
        """Close the runs a stopped process left open. Call once, before any check."""
        return self._repo.interrupt_open_runs(self._clock())

    @asynccontextmanager
    async def operation(self, account_id: str) -> AsyncIterator[tuple[Connector, Context]]:
        """The connector of an account and a context for it, with the account locked.

        For steps that the owner takes, so a paused account is not refused. Raises
        :class:`NotFoundError` for an unknown account and ``KeyError`` for an unknown or
        disabled connector.
        """
        async with self.lock(account_id):
            connector = self._registry.get(self._account(account_id).connector)
            async with self._context(account_id, connector) as ctx:
                yield connector, ctx

    async def check(self, account_id: str) -> RunOutcome:
        """Check one account and record how it went.

        Raises :class:`AccountPausedError`, without a run or a request, if the account
        waits for its owner.
        """
        async with self.lock(account_id):
            account = self._account(account_id)
            if account.state in _PAUSED:
                raise AccountPausedError("the account waits for its owner")
            started = self._clock()
            run_id = self._repo.start_run(account_id, started)
            # What the check decided counts even if closing the client then fails.
            decided: list[_Result] = []
            try:
                await self._bounded_check(account, decided)
            except asyncio.CancelledError:
                decided.append(_INTERRUPTED)
                raise
            except TimeoutError:
                decided.append(_failed(ErrorCategory.PROVIDER_UNAVAILABLE))
            except Exception as error:
                decided.append(_unexpected(error))
            finally:
                if decided:
                    self._record(account, run_id, started, decided[0])
            return decided[0].outcome

    async def keep_alive(self, account_id: str) -> None:
        """Refresh the stored session, and do nothing else."""
        async with self.lock(account_id):
            account = self._account(account_id)
            connector = self._connector(account)
            if account.state in _PAUSED or connector is None:
                return
            try:
                await self._refresh_stored(account_id, connector)
            except SessionExpired:
                # Without a person the others simply sign in again at the next check.
                if connector.manifest.interactive_login:
                    self._repo.set_state(account_id, AccountState.ACTION_REQUIRED)
                    self._note("keep_alive_expired", account)
            except ConnectorError as error:
                self._note("keep_alive_failed", account, category=error.category)
            except Exception as error:
                _log.error("unexpected error during keep-alive", exc_info=error)
                self._note("keep_alive_failed", account)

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

    async def _bounded_check(self, account: Account, decided: list[_Result]) -> None:
        async with asyncio.timeout(self._limit):
            connector = self._connector(account)
            if connector is None:
                # Waiting for the owner, so that it is not retried every day.
                decided.append(_failed(ErrorCategory.ACTION_REQUIRED))
                return
            async with self._context(account.id, connector) as ctx:
                decided.append(await self._attempt(account.id, connector, ctx))

    async def _attempt(self, account_id: str, connector: Connector, ctx: Context) -> _Result:
        """Fetch and store, turning every failure into what to record."""
        try:
            snapshot = await self._fetch(account_id, connector, ctx)
            return self._store(account_id, snapshot)
        except ConnectorError as error:
            return _failed(error.category)
        except SessionExpired:
            # Where signing in is automatic, being refused right after it makes no sense.
            if connector.manifest.interactive_login:
                return _failed(ErrorCategory.ACTION_REQUIRED)
            return _failed(ErrorCategory.FORMAT_CHANGED)
        except VaultError:
            return _VAULT_FAILED
        except TimeoutError:
            return _failed(ErrorCategory.PROVIDER_UNAVAILABLE)
        except Exception as error:
            return _unexpected(error)

    async def _fetch(self, account_id: str, connector: Connector, ctx: Context) -> Snapshot:
        session = self._vault.load(account_id, "session")
        signed_in = session is None
        if session is None:
            session = await self._login(account_id, connector, ctx)
        try:
            return await connector.fetch(ctx, session)
        except SessionExpired:
            pass
        try:
            # The fetch may have replaced the token before it failed.
            latest = self._vault.load(account_id, "session") or session
            renewed = await connector.refresh(ctx, latest)
            ctx.save_session(renewed)
            return await connector.fetch(ctx, renewed)
        except SessionExpired:
            if signed_in:
                raise
        return await connector.fetch(ctx, await self._login(account_id, connector, ctx))

    async def _login(self, account_id: str, connector: Connector, ctx: Context) -> Session:
        """Sign in with the stored credentials, unless that takes a person."""
        if connector.manifest.interactive_login:
            raise _needs_owner()
        credentials = self._vault.load(account_id, "credentials")
        if credentials is None:
            raise _needs_owner()
        session = await connector.login(ctx, credentials)
        if isinstance(session, Challenge):
            raise _needs_owner()
        ctx.save_session(session)
        return session

    def _store(self, account_id: str, snapshot: Snapshot) -> _Result:
        # Everything gone at once is more likely the provider's trouble than the truth.
        vanished = not snapshot.locations and bool(self._repo.list_locations(account_id))
        self._repo.save_locations(account_id, snapshot.locations, self._clock())
        bills = sum(len(location.bills) for location in snapshot.locations)
        if vanished or not snapshot.complete:
            return _Result(RunOutcome.PARTIAL, AccountState.FAILING, bills=bills)
        return _Result(RunOutcome.OK, AccountState.OK, bills=bills)

    async def _refresh_stored(self, account_id: str, connector: Connector) -> None:
        session = self._vault.load(account_id, "session")
        if session is None:
            return
        async with asyncio.timeout(self._limit), self._context(account_id, connector) as ctx:
            ctx.save_session(await connector.refresh(ctx, session))

    def _record(self, account: Account, run_id: str, started: datetime, result: _Result) -> None:
        now = self._clock()
        # The account, and with it the run, may have been deleted meanwhile.
        with suppress(NotFoundError):
            self._repo.finish_run(
                run_id, result.outcome, result.category, result.bills, now, state=result.state
            )
        self._note(
            result.event,
            account,
            outcome=result.outcome,
            category=result.category,
            bills=result.bills,
            duration_ms=int((now - started).total_seconds() * 1000),
        )

    def _note(self, event: str, account: Account, **fields: object) -> None:
        present = {name: value for name, value in fields.items() if value is not None}
        self._events.info(event, account=account.short_id, connector=account.connector, **present)
