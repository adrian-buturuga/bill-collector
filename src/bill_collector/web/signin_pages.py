"""The pages of the guided sign-in: its forms and routes. The flow is in :mod:`.signin`."""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import APIRouter
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bill_collector.connectors.base import (
    LONGEST_PASTE,
    Challenge,
    Connector,
    Credentials,
    Field,
    Reply,
)
from bill_collector.storage.repo import Account, NotFoundError
from bill_collector.vault import VaultError
from bill_collector.web.auth import Admin
from bill_collector.web.present import (
    find_account,
    is_busy,
    live_page,
    provider_name,
    renderer_of,
    whole_minute,
)
from bill_collector.web.signin import Pending, SignIns
from bill_collector.web.stopped import why_stopped

_LONGEST_VALUE = 1024
# A character can take twelve bytes in a form, and the whole of it has to fit into a request;
# the pasted text has a larger limit of its own, in :mod:`.shield`.
_LONGEST_REPLY = {"choice": 3, "code": 64, "paste": LONGEST_PASTE}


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
    keeps = connector.manifest.keeps_credentials
    if keeps and not _signins(request).needs_new_secrets(account):
        return stored
    return _without_secrets(connector, stored)


def _without_secrets(connector: Connector, values: Credentials) -> Credentials:
    secret = {item.name for item in connector.manifest.fields if item.secret}
    return {name: value for name, value in values.items() if name not in secret}


async def _form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {name: value for name, value in form.items() if isinstance(value, str)}


def _attempts_left(pending: Pending | None) -> int | None:
    """The tries left at the question shown, once one has failed. Sending a code has none."""
    if pending is None or pending.challenge.sends_code or not pending.failures:
        return None
    return pending.attempts_left


def _page(
    request: Request,
    session: Admin,
    account: Account,
    connector: Connector | None,
    entries: _Entries | None = None,
    first: Challenge | None = None,
) -> Response:
    """``first`` is the question of a connector without fields, if nothing is pending."""
    signins, owner = _signins(request), session.token_hash
    pending = signins.pending(owner, account.id)
    note = signins.note(owner, account.id)
    hold = request.app.state.services.scheduler.held_until(account.id)
    limit = signins.limit(account.id)
    manifest = connector.manifest if connector else None
    texts = note.texts if note else ()
    busy = is_busy(request, account.id)
    if manifest and not manifest.fields and not (pending or first or busy):
        texts = (*texts, "connect.unexpected")
    if entries is None and connector is not None:
        entries = _Entries(connector.manifest.fields, _usable(request, account, connector))
    question = pending.challenge if pending else first
    t = renderer_of(request).translator(request)
    records = request.app.state.services.repo.read_records()
    return live_page(
        request,
        "account_signin.html",
        busy,
        status=422 if entries and entries.errors else 200,
        account=account,
        provider=provider_name(request, account.connector),
        stopped=why_stopped(t, records, account.id),
        available=connector is not None,
        challenge=pending.challenge if pending else first,
        pending=pending is not None,
        resend=pending is not None and pending.sender is not None,
        instructions=manifest.instructions_key if manifest else None,
        keeps_credentials=manifest.keeps_credentials if manifest else True,
        attempts_left=_attempts_left(pending),
        step=pending.step if pending else signins.first_step(owner, account.id),
        note=texts,
        note_moment=note.moment if note else None,
        note_values=note.values if note else {},
        inputs=entries.inputs() if entries else [],
        limit=limit,
        limit_ends=whole_minute(limit.until) if limit else None,
        hold_ends=whole_minute(hold) if hold else None,
        confirmed=hold is not None and signins.is_confirmed(owner, account.id, hold),
        risky=signins.is_risky(account.id),
        longest_value=_LONGEST_VALUE,
        longest_reply=_LONGEST_REPLY[question.kind] if question else 0,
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
    connector, signins = _connector(request, account), _signins(request)
    first = None
    without_fields = connector is not None and not connector.manifest.fields
    if without_fields and signins.pending(session.token_hash, account.id) is None:
        first = await signins.first_question(account.id)
    return _page(request, session, account, connector, first=first)


@router.post("/accounts/{account_id}/signin")
async def start(request: Request, account_id: str, session: Admin) -> Response:
    """Sign in with the credentials typed, and those kept."""
    form = await _form(request)
    account = find_account(request, account_id)
    connector, signins = _connector(request, account), _signins(request)
    owner = session.token_hash
    # Without fields, a sign-in starts with the answer to a question.
    if connector is None or not connector.manifest.fields:
        return _back(account.id)
    if not signins.may_start(owner, account.id, form.get("step", "")):
        return _back(account.id)
    fields = connector.manifest.fields
    typed = {item.name: form.get(f"field_{item.name}", "") for item in fields}
    entries = _Entries(fields, _usable(request, account, connector), typed)
    if entries.errors:
        return _page(request, session, account, connector, entries)
    typed_in = entries.credentials
    keeps = connector.manifest.keeps_credentials
    kept = typed_in if keeps else _without_secrets(connector, typed_in)
    try:
        done = await signins.start(owner, account.id, typed_in, kept, _stored(request, account))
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
    connector = _connector(request, account)
    if connector is None:
        return _back(account.id)
    step = form.get("step", "")
    pending, first = signins.pending(owner, account.id), None
    if pending is None and not connector.manifest.fields:
        first = await signins.first_question(account.id)
        if not signins.may_start(owner, account.id, step) or first is None:
            return _back(account.id)
        question = first
    else:
        may_send = signins.may_send(owner, account.id, step)
        pending = signins.pending(owner, account.id)
        if not may_send or pending is None:
            return _back(account.id)
        question = pending.challenge
    # A browser sends each line break of a text as two characters.
    text = form.get("reply", "").replace("\r\n", "\n").strip()
    if len(text) > _LONGEST_REPLY[question.kind]:
        signins.refuse_answer(owner, account.id, "connect.answer_long")
        return _back(account.id)
    reply = _reply(question, text)
    if reply is None:
        signins.refuse_answer(owner, account.id, "connect.answer_invalid")
        return _back(account.id)
    try:
        if pending is None:
            done = await signins.start_with(owner, account.id, question, reply)
        else:
            done = await signins.answer(pending, reply)
    except NotFoundError:
        raise HTTPException(404) from None
    return _signed_in(request, account.id) if done else _back(account.id)


@router.post("/accounts/{account_id}/signin/another")
async def another_code(request: Request, account_id: str, session: Admin) -> Response:
    """Go back to the question where to send the code."""
    form = await _form(request)
    account = find_account(request, account_id)
    signins, owner = _signins(request), session.token_hash
    if signins.may_send(owner, account.id, form.get("step", "")):
        pending = signins.pending(owner, account.id)
        if pending is not None:
            signins.another_code(pending)
    return _back(account.id)


@router.post("/accounts/{account_id}/signin/restart")
async def restart(request: Request, account_id: str, session: Admin) -> Response:
    """Drop the question and go back to the credentials form."""
    account = find_account(request, account_id)
    _signins(request).restart(session.token_hash, account.id)
    return _back(account.id)
