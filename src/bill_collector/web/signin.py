"""Signing in at a provider, step by step, with the owner answering its questions.

A repeated sign-in can lock the owner out and each one may cost a text message, so the provider
is only contacted when the owner sends a form, and each form is taken once. No secret is stored
before a sign-in has succeeded. What is needed to finish one is kept in memory only, and a secret
that the connector does not keep only for the request that sends it.

A sign-in counts towards the limit once, with the first request that carries a secret, and once
more for each further code that is asked for; a further code is asked for no sooner than a minute
after the last, also by another sign-in. The time of each request that counts is on record before
it is made. If it sends the stored password, the account waits for its owner from then on, until
the result is known and leaves no doubt.
"""

import asyncio
import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import httpx

from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    NamesService,
    Reply,
    Session,
    SessionExpired,
)
from bill_collector.runner import PAUSED, Runner, category_of
from bill_collector.scheduler import REFUSALS, Scheduler
from bill_collector.storage.repo import (
    Account,
    AccountState,
    NotFoundError,
    Records,
    Repo,
    RunOutcome,
)
from bill_collector.vault import Vault
from bill_collector.attempts import Limit, NotCountedError
from bill_collector.web.present import CATEGORIES, whole_minute
from bill_collector.web.rendering import clean

_log = logging.getLogger(__name__)

# For one step, including every request it takes.
TIME_LIMIT = timedelta(seconds=60)
LIFETIME = timedelta(minutes=10)
MOST_PENDING = 8
_MOST_FAILURES = 3
_CLOCK_SLACK = timedelta(minutes=1)
# Before another code may be asked for; the last one may still be on its way.
_BETWEEN_CODES = timedelta(seconds=60)

# The texts for the keys that connectors put into their errors.
DETAILS = {
    "bad_request": "detail.unreadable",
    "bad_response": "detail.unreadable",
    "bot_page": "detail.bot_page",
    "broken_encoding": "detail.unreadable",
    "captcha": "detail.captcha",
    "conflicting_entries": "detail.unreadable",
    "copy_used": "detail.copy_used",
    "host_not_allowed": "detail.host_not_allowed",
    "http_status": "detail.http_status",
    "missing_fields": "detail.missing_fields",
    "network_error": "detail.network_error",
    "not_json": "detail.unreadable",
    "not_soap": "detail.unreadable",
    "not_the_text": "detail.not_the_text",
    "other_service": "detail.other_service",
    # Set by the application; what they say depends on the accounts, see ``stopped``.
    "service_changed": "detail.service_changed",
    "service_taken": "detail.service_taken",
    "soap_fault": "detail.soap_fault",
    "tokens_refused": "detail.tokens_refused",
    "rejected": "detail.rejected",
    "sign_in_needed": "detail.sign_in_needed",
    "renewal_refused": "detail.renewal_refused",
    "response_too_large": "detail.response_too_large",
    "unexpected_challenge": "detail.unexpected_challenge",
    "unknown_scenario": "detail.unknown_scenario",
    "unsupported_encoding": "detail.unreadable",
    "wrong_code": "detail.wrong_code",
}
# After these the same question may be answered again; without a category, time ran out.
_REPEATABLE = frozenset(
    {None, ErrorCategory.INVALID_CREDENTIALS, ErrorCategory.PROVIDER_UNAVAILABLE}
)
# After these it is clear that the password may be used again, or was dealt with otherwise.
_CLEAR = REFUSALS | {ErrorCategory.INVALID_CREDENTIALS, ErrorCategory.PROVIDER_UNAVAILABLE}


@dataclass(slots=True)
class Pending:
    """A question waiting for the owner, and what it takes to go on afterwards."""

    account_id: str
    # The web session that may answer.
    owner: str = field(repr=False)
    # Without the secrets, if the connector does not keep them.
    credentials: Credentials = field(repr=False)
    challenge: Challenge = field(repr=False)
    asked: datetime
    # Sent along with the answer and replaced each time, so that each form counts once.
    step: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    failures: int = 0
    # Counted apart, so that a code that could not be sent uses up no try at typing one.
    failed_sends: int = 0
    # Whether this sign-in has asked for a code, so that the next one is a further one.
    code_asked: bool = False
    # The choice that led to the latest code; another code starts from there.
    sender: Challenge | None = field(default=None, repr=False)
    in_use: bool = False
    timed_out: bool = False
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)

    @property
    def attempts_left(self) -> int:
        """How many more answers may fail."""
        failures = self.failed_sends if self.challenge.sends_code else self.failures
        return _MOST_FAILURES - failures


@dataclass(frozen=True, slots=True)
class Note:
    """How the last step went, as keys of texts."""

    texts: tuple[str, ...]
    written: datetime
    # The time that a text names, if one does.
    moment: datetime | None = None
    # What else the texts name, such as another account.
    values: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Confirmation:
    """The owner wants to sign in although the provider refused us. For one attempt."""

    until: datetime
    written: datetime


@dataclass(frozen=True, slots=True)
class _Failure:
    """Why a step did not succeed. No category means that it is unclear or our own fault."""

    texts: tuple[str, ...]
    category: ErrorCategory | None = None
    may_repeat: bool = False
    values: dict[str, str] = field(default_factory=dict)


class _Done:
    """The sign-in succeeded and is stored."""


type _Result = _Done | Challenge | _Failure
type _Contact = Callable[[Connector, Context], Awaitable[Session | Challenge]]

_TOO_SLOW = _Failure(("connect.too_slow",), may_repeat=True)
_UNEXPECTED = _Failure(("connect.unexpected",))
_ENDED = _Failure(("connect.ended",))


def _failure(error: ConnectorError) -> _Failure:
    detail, category = DETAILS.get(error.detail_key), category_of(error)
    if category is ErrorCategory.INVALID_CREDENTIALS or error.detail_key == "soap_fault":
        # Also raised for a wrong code, so the general text about passwords would not fit.
        # And an error at sign-in may be a refusal, which "please sign in" would not say.
        texts = [detail or "detail.rejected"]
    else:
        texts = [CATEGORIES[category], *([detail] if detail else [])]
    return _Failure(tuple(texts), category, category in _REPEATABLE)


def _refuse(request: httpx.Request) -> httpx.Response:
    raise RuntimeError("a connector without fields made a request before its first question")


def _do_not_save(session: Session) -> None:
    """A token replaced on the way is part of what the step returns; until then nothing counts."""


class SignIns:
    """Every sign-in under way. Lost at a restart, after which the owner starts again."""

    def __init__(
        self,
        repo: Repo,
        vault: Vault,
        runner: Runner,
        scheduler: Scheduler,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float],
    ) -> None:
        """Start with none. Attempts are counted together with those of the checks.

        ``monotonic`` gives seconds that pass evenly, whatever the ``clock`` is set to.
        """
        self._repo = repo
        self._vault = vault
        self._runner = runner
        self._scheduler = scheduler
        self._clock = clock
        self._monotonic = monotonic
        self._history = runner.attempts
        # By account: a second sign-in for the same one replaces the first.
        self._pending: dict[str, Pending] = {}
        # By web session and account.
        self._notes: dict[tuple[str, str], Note] = {}
        self._confirmed: dict[tuple[str, str], _Confirmation] = {}
        # When a code was last asked for, by account and in monotonic seconds: it stays,
        # whatever becomes of the sign-in.
        self._code_sent: dict[str, float] = {}
        # Accounts whose last credentials were rejected, so that none are sent again untyped.
        self._rejected: set[str] = set()
        self._key = secrets.token_bytes(32)
        self._attempts: dict[str, int] = {}

    # What the page shows

    def pending(self, owner: str, account_id: str) -> Pending | None:
        """The question this web session has to answer for the account, if there is one."""
        self._drop_expired()
        found = self._pending.get(account_id)
        return found if found is not None and found.owner == owner else None

    def note(self, owner: str, account_id: str) -> Note | None:
        """How the last step went."""
        self._drop_expired()
        return self._notes.get((owner, account_id))

    def first_step(self, owner: str, account_id: str) -> str:
        """What the credentials form sends along; the next attempt at the account ends it."""
        text = f"{account_id}\n{owner}\n{self._attempts.get(account_id, 0)}"
        return hmac.digest(self._key, text.encode(), "sha256").hex()

    def needs_new_secrets(self, account: Account) -> bool:
        """Whether the provider rejected what is stored or was typed last."""
        rejected = account.state is AccountState.INVALID_CREDENTIALS
        return rejected or account.id in self._rejected

    def limit(self, account_id: str) -> Limit | None:
        """Why the account may not be signed in to again yet, if so."""
        return self._history.limit(account_id)

    def is_risky(self, account_id: str) -> bool:
        """Whether another failure may make the provider lock the account."""
        return self._history.is_risky(account_id)

    def is_confirmed(self, owner: str, account_id: str, hold: datetime) -> bool:
        """Whether the owner wants to sign in once although the provider refused us."""
        self._drop_expired()
        confirmed = self._confirmed.get((owner, account_id))
        return confirmed is not None and confirmed.until == hold

    # Steps

    def confirm(self, owner: str, account_id: str) -> None:
        """Allow one sign-in in spite of the refusal that counts now; nothing is sent."""
        hold = self._scheduler.held_until(account_id)
        if hold is not None:
            self._confirmed[owner, account_id] = _Confirmation(hold, self._clock())

    def may_start(self, owner: str, account_id: str, step: str) -> bool:
        """Whether a sign-in may be sent now; otherwise the page says why not."""
        # The step of a question is for its answer.
        if not self.may_send(owner, account_id, step) or self.pending(owner, account_id):
            return False
        hold = self._scheduler.held_until(account_id)
        refused = hold is not None and not self.is_confirmed(owner, account_id, hold)
        if refused or self.limit(account_id):
            self._write(owner, account_id, "connect.not_sent")
            return False
        return True

    def may_send(self, owner: str, account_id: str, step: str) -> bool:
        """Whether a form is current and the account is free; otherwise leaves a note."""
        pending = self.pending(owner, account_id)
        current = pending.step if pending else self.first_step(owner, account_id)
        if not hmac.compare_digest(step.encode(errors="replace"), current.encode()):
            # Often the second half of a double click, so what is known already stays.
            if not self._is_busy(account_id) and self.note(owner, account_id) is None:
                key = "connect.outdated" if pending else "connect.outdated_start"
                self._write(owner, account_id, key)
            return False
        if self._is_busy(account_id):
            self._write(owner, account_id, "connect.busy")
            return False
        return True

    async def start(
        self,
        owner: str,
        account_id: str,
        credentials: Credentials,
        kept: Credentials,
        stored: Credentials | None,
    ) -> bool:
        """Sign in once, after :meth:`may_start`, and say whether that finished the sign-in.

        ``kept`` are those of the ``credentials`` that may be remembered. ``stored`` are the
        ones on record. If the provider rejects those, or it stays unclear what became of them,
        the account is paused, because a check would send them again.
        """
        if not self._begin_attempt(owner, account_id):
            return False

        async def log_in(connector: Connector, ctx: Context) -> Session | Challenge:
            return await connector.login(ctx, dict(credentials))

        result = await self._contact(account_id, log_in, credentials, kept, stored)
        if isinstance(result, Challenge):
            self._hold(Pending(account_id, owner, kept, result, self._clock()))
        elif isinstance(result, _Failure):
            if result.category is ErrorCategory.INVALID_CREDENTIALS:
                self._rejected.add(account_id)
            self._history.fail(account_id)
            self._write(owner, account_id, *result.texts, values=result.values)
        return isinstance(result, _Done)

    async def first_question(self, account_id: str) -> Challenge | None:
        """The question that a connector without fields starts with; nothing is sent for it.

        ``None`` if the account is busy or the connector does not come up with one.
        """
        if self._is_busy(account_id):
            return None
        try:
            async with (
                asyncio.timeout(TIME_LIMIT.total_seconds()),
                self._runner.operation(account_id) as (connector, ctx),
                httpx.AsyncClient(transport=httpx.MockTransport(_refuse)) as no_network,
            ):
                ctx = replace(ctx, http=no_network, save_session=_do_not_save)
                result = await connector.login(ctx, {})
        except NotFoundError:
            raise
        except Exception as error:
            _log.error("unexpected error before a sign-in", exc_info=error)
            return None
        return result if isinstance(result, Challenge) else None

    async def start_with(
        self, owner: str, account_id: str, question: Challenge, reply: Reply
    ) -> bool:
        """Answer the :meth:`first_question`, after :meth:`may_start`; as :meth:`answer`."""
        if not self._begin_attempt(owner, account_id):
            return False
        pending = Pending(account_id, owner, {}, question, self._clock())
        self._hold(pending)
        return await self.answer(pending, reply)

    def another_code(self, pending: Pending) -> None:
        """Ask again where to send the code, after :meth:`may_send`; nothing is sent."""
        owner, account_id = pending.owner, pending.account_id
        if pending.challenge.kind != "code" or pending.sender is None:
            return
        # Not only when the choice is made: the code already received would be given up.
        if self._is_limited(owner, account_id) or self._is_too_soon(owner, account_id):
            return
        self._drop(account_id)
        step, now = secrets.token_urlsafe(32), self._clock()
        self._hold(replace(pending, challenge=pending.sender, asked=now, step=step, timer=None))

    async def answer(self, pending: Pending, reply: Reply) -> bool:
        """Send an answer once, after :meth:`may_send`; whether that finished the sign-in."""
        sending = pending.challenge.sends_code
        if sending:
            owner, account_id = pending.owner, pending.account_id
            if self._is_too_soon(owner, account_id):
                return False
            # The first code belongs to the sign-in, which is counted already.
            if pending.code_asked and not self._count(owner, account_id):
                return False
            # Before the request: the code may go out whatever becomes of it.
            pending.code_asked = True
            self._code_sent[account_id] = self._monotonic()
        pending.step = secrets.token_urlsafe(32)
        pending.in_use = True
        self._notes.pop((pending.owner, pending.account_id), None)

        async def send(connector: Connector, ctx: Context) -> Session | Challenge:
            return await connector.answer(ctx, pending.challenge, reply)

        kept = pending.credentials
        try:
            result = await self._contact(pending.account_id, send, kept, kept, None)
        except NotFoundError:
            self.forget_account(pending.account_id)
            raise
        finally:
            pending.in_use = False
            # The wait runs from the end of the request, which may have taken as long. A
            # deleted account has been forgotten by now.
            if sending and pending.account_id in self._code_sent:
                self._code_sent[pending.account_id] = self._monotonic()
        # Signed out meanwhile, unless this is still the one.
        wanted = self._pending.get(pending.account_id) is pending
        if isinstance(result, _Done):
            if wanted:
                self._drop(pending.account_id)
            return True
        if wanted:
            self._go_on(pending, result)
        return False

    def _begin_attempt(self, owner: str, account_id: str) -> bool:
        """Take the form of a new sign-in and count it; false if nothing may be sent.

        Nothing is awaited here, so that the same form cannot come through twice.
        """
        self._attempts[account_id] = self._attempts.get(account_id, 0) + 1
        if not self._count(owner, account_id):
            return False
        self._confirmed.pop((owner, account_id), None)
        self._drop(account_id)
        self._notes.pop((owner, account_id), None)
        return True

    def _count(self, owner: str, account_id: str) -> bool:
        """Write down a request that counts, before it is made; false if it must not be."""
        if self._is_limited(owner, account_id):
            return False
        try:
            self._history.add(account_id)
        except NotCountedError:
            self._write(owner, account_id, "connect.not_counted")
            return False
        return True

    def _is_limited(self, owner: str, account_id: str) -> bool:
        """Whether the limit is reached; then a note says so."""
        limit = self.limit(account_id)
        if limit is None:
            return False
        moment = whole_minute(limit.until)
        self._write(owner, account_id, limit.text, "connect.not_sent", moment=moment)
        return True

    def _next_code(self, account_id: str) -> datetime | None:
        """From when another code may be asked for, if that is not now."""
        sent = self._code_sent.get(account_id)
        if sent is None:
            return None
        left = sent + _BETWEEN_CODES.total_seconds() - self._monotonic()
        return self._clock() + timedelta(seconds=left) if left > 0 else None

    def _is_too_soon(self, owner: str, account_id: str) -> bool:
        """Whether the last code was asked for just now; then a note says so."""
        earliest = self._next_code(account_id)
        if earliest is None:
            return False
        moment = whole_minute(earliest)
        self._write(owner, account_id, "connect.another_soon", moment=moment)
        return True

    def _go_on(self, pending: Pending, result: Challenge | _Failure) -> None:
        """Keep the next question, or the same one after a failure, or give up."""
        sending = pending.challenge.sends_code
        if isinstance(result, Challenge):
            asked = (pending.challenge.kind, pending.challenge.prompt_key)
            # A provider that repeats its question instead of refusing gets no further tries.
            same = (result.kind, result.prompt_key) == asked
            failed_sends = pending.failed_sends + (same and sending)
            if sending or result.sends_code:
                # The tries at typing a code stay, also while another one is asked for;
                # those at another question are not tries at the code.
                of_code = sending or pending.challenge.kind == "code"
                failures = pending.failures if of_code else 0
            else:
                failures = pending.failures + 1 if same else 0
            self._drop(pending.account_id)
            if max(failures, failed_sends) >= _MOST_FAILURES:
                self._history.fail(pending.account_id)
                self._write(pending.owner, pending.account_id, "connect.start_again")
                return
            following = Pending(
                pending.account_id,
                pending.owner,
                pending.credentials,
                result,
                self._clock(),
                failures=failures,
                failed_sends=failed_sends,
                code_asked=pending.code_asked,
                sender=pending.sender,
            )
            if result.kind == "code" and sending:
                following.sender = pending.challenge
            self._hold(following)
            return
        if sending:
            pending.failed_sends += 1
        else:
            pending.failures += 1
        texts, moment = result.texts, None
        # A code that the provider has taken cannot be typed again.
        used = bool(pending.challenge.state.get("code_accepted"))
        if used:
            texts = (*texts, "connect.code_used")
        may_repeat = result.may_repeat and not used
        if not may_repeat or not pending.attempts_left or self._is_expired(pending):
            self._drop(pending.account_id)
            self._history.fail(pending.account_id)
            texts = tuple(dict.fromkeys((*texts, "connect.start_again")))
        if sending and (wait_ends := self._next_code(pending.account_id)):
            texts = (*texts, "connect.code_may_arrive")
            # The limit, or a refusal by the provider, may hold longer than the wait.
            limit = self.limit(pending.account_id)
            ends = (
                wait_ends,
                limit and limit.until,
                self._scheduler.held_until(pending.account_id),
            )
            moment = whole_minute(max(end for end in ends if end))
        self._write(pending.owner, pending.account_id, *texts, moment=moment, values=result.values)

    async def _contact(
        self,
        account_id: str,
        act: _Contact,
        sent: Credentials,
        kept: Credentials,
        stored: Credentials | None,
    ) -> _Result:
        """One step at the provider, with the account locked for no longer than the limit.

        ``stored`` are the credentials on record, if the step sends the password. ``kept`` are
        stored if the sign-in is finished.
        """
        # What was decided counts even if closing the client then fails or takes too long.
        decided: list[_Result] = []
        started = self._clock()
        try:
            async with (
                asyncio.timeout(TIME_LIMIT.total_seconds()),
                self._runner.operation(account_id) as (connector, ctx),
            ):
                ctx = replace(ctx, save_session=_do_not_save)
                state = self._begin(account_id, connector, sent, stored)
                try:
                    step = self._step(account_id, connector, act(connector, ctx), kept)
                    decided.append(await step)
                except (TimeoutError, asyncio.CancelledError):
                    # No answer in time, or a shutdown: that may be tried again.
                    self._give_back(account_id, state)
                    raise
                if isinstance(decided[0], _Failure) and decided[0].category in REFUSALS:
                    self._note_refusal(account_id, decided[0].category, started)
                self._settle(account_id, connector, decided[0], state, sent == stored)
        except NotFoundError:
            raise
        except TimeoutError:
            decided.append(_TOO_SLOW)
        except Exception as error:
            # The log formatter writes the type and our own frames, never the message.
            _log.error("unexpected error during a sign-in", exc_info=error)
            decided.append(_UNEXPECTED)
        if all(account.id != account_id for account in self._repo.list_accounts()):
            raise NotFoundError("no such account")
        return decided[0]

    def _begin(
        self,
        account_id: str,
        connector: Connector,
        credentials: Credentials,
        stored: Credentials | None,
    ) -> AccountState | None:
        """Record the attempt before anything is sent. The account must be locked.

        If a password on record is about to be sent, the account is paused, and the result is
        the state to give back to it. Otherwise that is ``None``.
        """
        state = next((a.state for a in self._repo.list_accounts() if a.id == account_id), None)
        secret = [item.name for item in connector.manifest.fields if item.secret]
        again = stored is not None and (
            credentials == stored
            # The name may be another one; it is the password that must not be sent twice.
            or any(name in stored and stored[name] == credentials.get(name) for name in secret)
        )
        if not again or state in PAUSED:
            self._repo.begin_sign_in(account_id, self._clock())
            return None
        self._repo.begin_sign_in(account_id, self._clock(), state=AccountState.ACTION_REQUIRED)
        return state

    def _give_back(self, account_id: str, state: AccountState | None) -> None:
        if state is not None:
            self._repo.set_state(account_id, state)

    def _settle(
        self,
        account_id: str,
        connector: Connector,
        result: _Result,
        state: AccountState | None,
        are_stored: bool,
    ) -> None:
        """Set the state after a step that did not raise. The account must be locked.

        Whatever is not clear leaves the account waiting for its owner.
        """
        if isinstance(result, _Done):
            return
        if isinstance(result, Challenge):
            # If checks sign in by themselves, they would send the password for nothing.
            if connector.manifest.interactive_login:
                self._give_back(account_id, state)
        elif result.category is ErrorCategory.INVALID_CREDENTIALS and are_stored:
            self._repo.set_state(account_id, AccountState.INVALID_CREDENTIALS)
        elif result.category in _CLEAR:
            self._give_back(account_id, state)

    def _note_refusal(
        self, account_id: str, category: ErrorCategory | None, started: datetime
    ) -> None:
        """As a check, because that is what the scheduler goes by, also after a restart."""
        run = self._repo.start_run(account_id, started)
        # The sign-in did not succeed, so why the account stopped still holds.
        self._repo.finish_run(run, RunOutcome.FAILED, category, 0, self._clock(), keep_stopped=True)

    async def _step(
        self,
        account_id: str,
        connector: Connector,
        answer: Awaitable[Session | Challenge],
        credentials: Credentials,
    ) -> _Result:
        """Wait for the provider and store the session if that was the last step."""
        try:
            result = await answer
        except ConnectorError as error:
            return _failure(error)
        except SessionExpired:
            return _ENDED
        if isinstance(result, Challenge):
            if result.kind == "choice" and not result.options:
                return _failure(ConnectorError(ErrorCategory.FORMAT_CHANGED, "missing_fields"))
            return result
        if refused := self._refused_service(account_id, connector, result):
            return refused
        self._vault.store_sign_in(account_id, credentials, result)
        self._runner.drop_unsaved(account_id)
        self._rejected.discard(account_id)
        self._history.succeed(account_id)
        return _Done()

    def _refused_service(
        self, account_id: str, connector: Connector, session: Session
    ) -> _Failure | None:
        """Why a session must not be stored: it is for a service that the account may not have.

        Asked before anything is stored, so that a working session stays. If it cannot be told,
        the session is stored, so that it is not lost, and the first check judges it.
        """
        if not (connector.manifest.unique_locations and isinstance(connector, NamesService)):
            return None
        try:
            return self._wrong_service(account_id, connector, session)
        except Exception as error:
            _log.warning("could not compare the services of accounts", exc_info=error)
            return None

    def _wrong_service(
        self, account_id: str, connector: NamesService, session: Session
    ) -> _Failure | None:
        records = self._repo.read_records()
        service = connector.service_of(session)
        own = records.bindings.get(account_id, frozenset())
        if service is None or service in own:
            return None
        holder = self._holder(records, account_id, connector, service)
        if not own:
            if holder is None:
                return None
            texts: tuple[str, ...] = ("connect.service_taken",)
            values = {"account": holder}
        else:
            values = {"number": min(own)[-4:]}
            texts = ("detail.service_changed", "connect.nothing_stored")
            if holder is not None:
                values["account"] = holder
                texts = ("detail.service_changed_taken", "connect.nothing_stored")
        # The question stays, for the text of the right service.
        return _Failure(texts, may_repeat=True, values=values)

    def _holder(
        self, records: Records, account_id: str, connector: NamesService, service: str
    ) -> str | None:
        """The label of another account of this provider that has the service."""
        [own] = [account for account in records.accounts if account.id == account_id]
        others = [
            account
            for account in records.accounts
            if account.connector == own.connector and account.id != account_id
        ]
        for account in others:
            if service in records.bindings.get(account.id, ()):
                return clean(account.label)
        # One that has not been read yet names its service only in its session.
        for account in others:
            if account.id not in records.bindings:
                stored = self._vault.load(account.id, "session")
                if stored is not None and connector.service_of(stored) == service:
                    return clean(account.label)
        return None

    # Remembering and forgetting

    def restart(self, owner: str, account_id: str) -> None:
        """Give up on the question of this web session; nothing is sent."""
        if self._is_busy(account_id):
            self._write(owner, account_id, "connect.busy")
        elif self.pending(owner, account_id):
            self._drop(account_id)

    def refuse_answer(self, owner: str, account_id: str, text: str) -> None:
        """Say why an answer cannot be right. It was not sent, so it does not count."""
        self._write(owner, account_id, text)

    def forget_session(self, owner: str) -> None:
        """Drop what belongs to a web session that has ended."""
        for account_id in [p.account_id for p in self._pending.values() if p.owner == owner]:
            self._drop(account_id)
        self._notes = {key: note for key, note in self._notes.items() if key[0] != owner}
        self._confirmed = {key: c for key, c in self._confirmed.items() if key[0] != owner}

    def forget_account(self, account_id: str) -> None:
        """Drop what belongs to an account that was deleted."""
        self._drop(account_id)
        self._rejected.discard(account_id)
        self._code_sent.pop(account_id, None)
        self._attempts.pop(account_id, None)
        self._history.forget(account_id)
        self._notes = {key: note for key, note in self._notes.items() if key[1] != account_id}
        self._confirmed = {key: c for key, c in self._confirmed.items() if key[1] != account_id}

    def forget_all(self) -> None:
        """Drop everything that belongs to a web session, because all have ended."""
        for account_id in list(self._pending):
            self._drop(account_id)
        self._notes.clear()
        self._confirmed.clear()

    def _is_busy(self, account_id: str) -> bool:
        return self._runner.lock(account_id).locked()

    def _write(
        self,
        owner: str,
        account_id: str,
        *texts: str,
        moment: datetime | None = None,
        values: dict[str, str] | None = None,
    ) -> None:
        self._notes[owner, account_id] = Note(texts, self._clock(), moment, values or {})

    def _hold(self, pending: Pending) -> None:
        """Keep a question until it is answered or too old, unless nobody can answer it."""
        if self._repo.get_session(pending.owner) is None:
            return
        while len(self._pending) >= MOST_PENDING:
            self._drop(next(iter(self._pending)))
        # The timer clears the memory even if nobody comes back.
        loop = asyncio.get_running_loop()
        pending.timer = loop.call_later(LIFETIME.total_seconds(), self._time_out, pending)
        self._pending[pending.account_id] = pending

    def _drop(self, account_id: str) -> None:
        pending = self._pending.pop(account_id, None)
        if pending is not None:
            # Whatever the last note said was about this question.
            self._notes.pop((pending.owner, account_id), None)
            if pending.timer is not None:
                pending.timer.cancel()

    def _time_out(self, pending: Pending) -> None:
        pending.timed_out = True
        self._drop_expired()

    def _is_expired(self, pending: Pending) -> bool:
        return pending.timed_out or self._is_old(pending.asked)

    def _is_old(self, moment: datetime) -> bool:
        age = self._clock() - moment
        # From the future if the clock was set back, and might then never be old.
        return age >= LIFETIME or age < -_CLOCK_SLACK

    def _drop_expired(self) -> None:
        for pending in list(self._pending.values()):
            # One that is being answered right now is dealt with when the provider is done.
            if self._is_expired(pending) and not pending.in_use:
                self._drop(pending.account_id)
        self._notes = {k: note for k, note in self._notes.items() if not self._is_old(note.written)}
        self._confirmed = {k: c for k, c in self._confirmed.items() if not self._is_old(c.written)}
