"""Signing in at a provider, step by step, with the owner answering its questions.

A repeated sign-in can lock the owner out and each one may cost a text message, so the provider
is only contacted when the owner sends a form, and each form counts once. No secret is stored
before a sign-in has succeeded. What is needed to finish one is kept in memory only.

The time of each attempt is on record before it is made. If it sends the stored password, the
account waits for its owner from then on, until the result is known and leaves no doubt.
"""

import asyncio
import hmac
import logging
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Field,
    Reply,
    Session,
    SessionExpired,
)
from bill_collector.runner import PAUSED, Runner, category_of
from bill_collector.scheduler import REFUSALS, Scheduler
from bill_collector.storage.repo import Account, AccountState, NotFoundError, Repo, RunOutcome
from bill_collector.vault import Vault, VaultError
from bill_collector.attempts import Limit, NotCountedError
from bill_collector.web.auth import Admin
from bill_collector.web.present import (
    CATEGORIES,
    find_account,
    is_busy,
    live_page,
    provider_name,
    whole_minute,
)

_log = logging.getLogger(__name__)

# For one step, including every request it takes.
TIME_LIMIT = timedelta(seconds=60)
LIFETIME = timedelta(minutes=10)
MOST_PENDING = 8
_MOST_FAILURES = 3
_CLOCK_SLACK = timedelta(minutes=1)
_LONGEST_VALUE = 1024
# A character can take twelve bytes in a form, and the whole of it has to fit into 64 KiB.
_LONGEST_REPLY = {"choice": 3, "code": 64, "paste": 5000}

# The texts for the keys that connectors put into their errors.
DETAILS = {
    "bad_request": "detail.unreadable",
    "bad_response": "detail.unreadable",
    "bot_page": "detail.bot_page",
    "broken_encoding": "detail.unreadable",
    "conflicting_entries": "detail.unreadable",
    "host_not_allowed": "detail.host_not_allowed",
    "http_status": "detail.http_status",
    "missing_fields": "detail.missing_fields",
    "network_error": "detail.network_error",
    "not_json": "detail.unreadable",
    "not_soap": "detail.unreadable",
    "soap_fault": "detail.soap_fault",
    "rejected": "detail.rejected",
    "response_too_large": "detail.response_too_large",
    "unexpected_challenge": "detail.unexpected_challenge",
    "unknown_scenario": "detail.unknown_scenario",
    "unsupported_encoding": "detail.unreadable",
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
    credentials: Credentials = field(repr=False)
    challenge: Challenge = field(repr=False)
    asked: datetime
    # Sent along with the answer and replaced each time, so that each form counts once.
    step: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    failures: int = 0
    in_use: bool = False
    timed_out: bool = False
    timer: asyncio.TimerHandle | None = field(default=None, repr=False)

    @property
    def attempts_left(self) -> int:
        """How many more answers may fail."""
        return _MOST_FAILURES - self.failures


@dataclass(frozen=True, slots=True)
class Note:
    """How the last step went, as keys of texts."""

    texts: tuple[str, ...]
    written: datetime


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
    ) -> None:
        """Start with none. Attempts are counted together with those of the checks."""
        self._repo = repo
        self._vault = vault
        self._runner = runner
        self._scheduler = scheduler
        self._clock = clock
        self._history = runner.attempts
        # By account: a second sign-in for the same one replaces the first.
        self._pending: dict[str, Pending] = {}
        # By web session and account.
        self._notes: dict[tuple[str, str], Note] = {}
        self._confirmed: dict[tuple[str, str], _Confirmation] = {}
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
        self, owner: str, account_id: str, credentials: Credentials, stored: Credentials | None
    ) -> bool:
        """Sign in once, after :meth:`may_start`, and say whether that finished the sign-in.

        ``stored`` are the credentials on record. If the provider rejects those, or it stays
        unclear what became of them, the account is paused, because a check would send them again.
        """
        # Before anything is awaited, so that the same form cannot come through twice.
        self._attempts[account_id] = self._attempts.get(account_id, 0) + 1
        try:
            self._history.add(account_id)
        except NotCountedError:
            self._write(owner, account_id, "connect.not_counted")
            return False
        self._confirmed.pop((owner, account_id), None)
        self._drop(account_id)
        self._notes.pop((owner, account_id), None)

        async def log_in(connector: Connector, ctx: Context) -> Session | Challenge:
            return await connector.login(ctx, dict(credentials))

        result = await self._contact(account_id, log_in, credentials, stored)
        if isinstance(result, Challenge):
            self._hold(Pending(account_id, owner, credentials, result, self._clock()))
        elif isinstance(result, _Failure):
            if result.category is ErrorCategory.INVALID_CREDENTIALS:
                self._rejected.add(account_id)
            self._history.fail(account_id)
            self._write(owner, account_id, *result.texts)
        return isinstance(result, _Done)

    async def answer(self, pending: Pending, reply: Reply) -> bool:
        """Send an answer once, after :meth:`may_send`; whether that finished the sign-in."""
        pending.step = secrets.token_urlsafe(32)
        pending.in_use = True
        self._notes.pop((pending.owner, pending.account_id), None)

        async def send(connector: Connector, ctx: Context) -> Session | Challenge:
            return await connector.answer(ctx, pending.challenge, reply)

        try:
            result = await self._contact(pending.account_id, send, pending.credentials, None)
        except NotFoundError:
            self.forget_account(pending.account_id)
            raise
        finally:
            pending.in_use = False
        # Signed out meanwhile, unless this is still the one.
        wanted = self._pending.get(pending.account_id) is pending
        if isinstance(result, _Done):
            if wanted:
                self._drop(pending.account_id)
            return True
        if wanted:
            self._go_on(pending, result)
        return False

    def _go_on(self, pending: Pending, result: Challenge | _Failure) -> None:
        """Keep the next question, or the same one after a failure, or give up."""
        if isinstance(result, Challenge):
            # A provider that repeats its question instead of refusing gets no further tries.
            same = result.kind == pending.challenge.kind
            failures = pending.failures + 1 if same else 0
            self._drop(pending.account_id)
            if failures >= _MOST_FAILURES:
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
            )
            self._hold(following)
            return
        pending.failures += 1
        texts = result.texts
        if not result.may_repeat or not pending.attempts_left or self._is_expired(pending):
            self._drop(pending.account_id)
            self._history.fail(pending.account_id)
            texts = tuple(dict.fromkeys((*texts, "connect.start_again")))
        self._write(pending.owner, pending.account_id, *texts)

    async def _contact(
        self, account_id: str, act: _Contact, credentials: Credentials, stored: Credentials | None
    ) -> _Result:
        """One step at the provider, with the account locked for no longer than the limit.

        ``stored`` are the credentials on record, if the step sends the password.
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
                state = self._begin(account_id, connector, credentials, stored)
                try:
                    decided.append(await self._step(account_id, act(connector, ctx), credentials))
                except (TimeoutError, asyncio.CancelledError):
                    # No answer in time, or a shutdown: that may be tried again.
                    self._give_back(account_id, state)
                    raise
                if isinstance(decided[0], _Failure) and decided[0].category in REFUSALS:
                    self._note_refusal(account_id, decided[0].category, started)
                self._settle(account_id, connector, decided[0], state, credentials == stored)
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
        self._repo.finish_run(run, RunOutcome.FAILED, category, 0, self._clock())

    async def _step(
        self,
        account_id: str,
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
        self._vault.store_sign_in(account_id, credentials, result)
        self._rejected.discard(account_id)
        self._history.succeed(account_id)
        return _Done()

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

    def _write(self, owner: str, account_id: str, *texts: str) -> None:
        self._notes[owner, account_id] = Note(texts, self._clock())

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


# Forms


@dataclass(frozen=True, slots=True)
class Input:
    """One field as shown. ``value`` is only ever set for a field that is not secret."""

    name: str
    label_key: str
    secret: bool
    required: bool
    saved: bool
    value: str
    error: str | None


class _Entries:
    """What the owner typed into the credentials form, joined with what is stored."""

    def __init__(
        self,
        fields: tuple[Field, ...],
        stored: Mapping[str, str],
        typed: Mapping[str, str] | None = None,
    ) -> None:
        """``stored`` without the secrets that may not be used again."""
        self._fields = fields
        self._stored = stored
        self._typed = typed
        self.credentials: Credentials = {}
        self.errors: dict[str, str] = {}
        for item in fields if typed is not None else ():
            self._read(item, (typed or {}).get(item.name, ""))

    def _read(self, item: Field, text: str) -> None:
        # A space may be part of a password, but not of a user name.
        value = text if item.secret else text.strip()
        if not value and item.secret:
            value = self._stored.get(item.name, "")
        if not value:
            if item.required:
                self.errors[item.name] = "connect.required"
            return
        if len(value) > _LONGEST_VALUE:
            self.errors[item.name] = "connect.too_long"
            return
        if item.pattern is not None and not re.fullmatch(item.pattern, value):
            self.errors[item.name] = "connect.invalid"
            return
        self.credentials[item.name] = value

    def inputs(self) -> list[Input]:
        """The fields to show. A secret is never part of them, whatever happened."""
        shown = self._stored if self._typed is None else self._typed
        return [
            Input(
                name=item.name,
                label_key=item.label_key,
                secret=item.secret,
                required=item.required,
                saved=item.secret and bool(self._stored.get(item.name)),
                value="" if item.secret else shown.get(item.name, "")[:_LONGEST_VALUE],
                error=self.errors.get(item.name),
            )
            for item in self._fields
        ]


def _reply(challenge: Challenge, text: str) -> Reply | None:
    """The answer in the form the connector expects, or ``None`` if it cannot be one."""
    if not text:
        return None
    if challenge.kind != "choice":
        return text
    # Choices are numbered in the form, so that nothing of the provider's comes back.
    if not re.fullmatch("[0-9]+", text) or int(text) >= len(challenge.options):
        return None
    return challenge.options[int(text)][0]


router = APIRouter(default_response_class=HTMLResponse)


def _signins(request: Request) -> SignIns:
    signins: SignIns = request.app.state.signins
    return signins


def _connector(request: Request, account: Account) -> Connector | None:
    try:
        connector: Connector = request.app.state.services.registry.get(account.connector)
    except KeyError:
        return None
    return connector


def _stored(request: Request, account: Account) -> Credentials | None:
    """The credentials on record; ones that cannot be read are asked for again."""
    try:
        stored: Credentials | None = request.app.state.services.vault.load(
            account.id, "credentials"
        )
    except VaultError:
        return None
    return stored


def _usable(request: Request, account: Account, connector: Connector) -> Credentials:
    """The stored values that the form may show or keep using."""
    stored = _stored(request, account) or {}
    if not _signins(request).needs_new_secrets(account):
        return stored
    secret = {item.name for item in connector.manifest.fields if item.secret}
    return {name: value for name, value in stored.items() if name not in secret}


async def _form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {name: value for name, value in form.items() if isinstance(value, str)}


def _page(
    request: Request,
    session: Admin,
    account: Account,
    connector: Connector | None,
    entries: _Entries | None = None,
) -> Response:
    signins, owner = _signins(request), session.token_hash
    pending = signins.pending(owner, account.id)
    note = signins.note(owner, account.id)
    hold = request.app.state.services.scheduler.held_until(account.id)
    limit = signins.limit(account.id)
    if entries is None and connector is not None:
        entries = _Entries(connector.manifest.fields, _usable(request, account, connector))
    return live_page(
        request,
        "account_signin.html",
        is_busy(request, account.id),
        status=422 if entries and entries.errors else 200,
        account=account,
        provider=provider_name(request, account.connector),
        available=connector is not None,
        challenge=pending.challenge if pending else None,
        attempts_left=pending.attempts_left if pending and pending.failures else None,
        step=pending.step if pending else signins.first_step(owner, account.id),
        note=note.texts if note else (),
        inputs=entries.inputs() if entries else [],
        limit=limit,
        limit_ends=whole_minute(limit.until) if limit else None,
        hold_ends=whole_minute(hold) if hold else None,
        confirmed=hold is not None and signins.is_confirmed(owner, account.id, hold),
        risky=signins.is_risky(account.id),
        longest_value=_LONGEST_VALUE,
        longest_reply=_LONGEST_REPLY[pending.challenge.kind] if pending else 0,
    )


def _back(account_id: str) -> Response:
    return RedirectResponse(f"/accounts/{account_id}/signin", 303)


def _signed_in(request: Request, account_id: str) -> Response:
    """Start a check, which is what the owner signed in for."""
    started = request.app.state.services.scheduler.check_now(account_id, after_sign_in=True)
    notice = "signed_in" if started else f"signed_in_only&about={account_id}"
    return RedirectResponse(f"/?notice={notice}", 303)


@router.get("/accounts/{account_id}/signin")
async def sign_in_page(request: Request, account_id: str, session: Admin) -> Response:
    """The credentials form, or the question the provider asked."""
    account = find_account(request, account_id)
    return _page(request, session, account, _connector(request, account))


@router.post("/accounts/{account_id}/signin")
async def start(request: Request, account_id: str, session: Admin) -> Response:
    """Sign in with the credentials typed, and those kept."""
    form = await _form(request)
    account = find_account(request, account_id)
    connector, signins = _connector(request, account), _signins(request)
    owner = session.token_hash
    if connector is None or not signins.may_start(owner, account.id, form.get("step", "")):
        return _back(account.id)
    fields = connector.manifest.fields
    typed = {item.name: form.get(f"field_{item.name}", "") for item in fields}
    entries = _Entries(fields, _usable(request, account, connector), typed)
    if entries.errors:
        return _page(request, session, account, connector, entries)
    try:
        done = await signins.start(
            owner, account.id, entries.credentials, _stored(request, account)
        )
    except NotFoundError:
        signins.forget_account(account.id)
        raise HTTPException(404) from None
    return _signed_in(request, account.id) if done else _back(account.id)


@router.post("/accounts/{account_id}/signin/anyway")
async def try_anyway(request: Request, account_id: str, session: Admin) -> Response:
    """Show the credentials form although the provider refused us not long ago."""
    account = find_account(request, account_id)
    _signins(request).confirm(session.token_hash, account.id)
    return _back(account.id)


@router.post("/accounts/{account_id}/signin/answer")
async def answer(request: Request, account_id: str, session: Admin) -> Response:
    """Pass the owner's answer on to the provider."""
    form = await _form(request)
    account = find_account(request, account_id)
    signins, owner = _signins(request), session.token_hash
    if _connector(request, account) is None:
        return _back(account.id)
    may_send = signins.may_send(owner, account.id, form.get("step", ""))
    pending = signins.pending(owner, account.id)
    if not may_send or pending is None:
        return _back(account.id)
    text = form.get("reply", "").strip()
    if len(text) > _LONGEST_REPLY[pending.challenge.kind]:
        signins.refuse_answer(owner, account.id, "connect.answer_long")
        return _back(account.id)
    reply = _reply(pending.challenge, text)
    if reply is None:
        signins.refuse_answer(owner, account.id, "connect.answer_invalid")
        return _back(account.id)
    try:
        done = await signins.answer(pending, reply)
    except NotFoundError:
        raise HTTPException(404) from None
    return _signed_in(request, account.id) if done else _back(account.id)


@router.post("/accounts/{account_id}/signin/restart")
async def restart(request: Request, account_id: str, session: Admin) -> Response:
    """Drop the question and go back to the credentials form."""
    account = find_account(request, account_id)
    _signins(request).restart(session.token_hash, account.id)
    return _back(account.id)
