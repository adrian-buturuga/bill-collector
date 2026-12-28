"""Digi Romania, through the web pages of its account site.

The owner signs in with email and password, has a code sent to a phone or by email, types it,
and confirms an address if asked. The session is the cookies; the password is not kept, so a
check can never sign in, and never makes Digi send a code.

A large page takes seconds to parse and to read, so that is done in another thread, and the
application keeps answering. A thread cannot be stopped: after a cancellation or the time limit
it ends by itself, and what it makes is dropped. It changes nothing that anybody else sees.

The request formats are adapted from mbaciu/ha-digi-ro (MIT), which builds on
HAForgeLabs/utilitati_romania (MIT); see THIRD_PARTY_NOTICES.md.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import httpx

from bill_collector.connectors.base import (
    Challenge,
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
from bill_collector.connectors.common import check_refusal, format_changed, rejected
from bill_collector.connectors.digi_pages import (
    Details,
    Listing,
    Row,
    addresses,
    asks_captcha,
    bill_details,
    bill_list,
    code_field,
    code_page,
    destinations,
    has_radios,
    login_form,
    names_captcha,
    own_site,
    read_bills,
    read_details,
)
from bill_collector.connectors.http import is_html, send
from bill_collector.connectors.pages import (
    Element,
    PageError,
    UnreadableNumberError,
    cookies,
    held_cookies,
    parse,
    restore,
    tidy_cookies,
)
from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money

_HOST = "www.digi.ro"
_BASE = f"https://{_HOST}"
_LOGIN = "/auth/login?redirectTo=%2F"
_SEND = "/api-post-2fa-send-code"
_CHECK = "/api-post-2fa-validate-code"
_ADDRESSES = "/auth/address-select?redirectTo=%2F"
_CONFIRM = "/store/address-confirm-existing"
_INVOICES = "/my-account/invoices"
_DETAILS = "/my-account/invoices/details"

_CHANNEL = "connector.digi.choose_channel"
_CODE = "connector.digi.enter_code"
_ADDRESS = "connector.digi.choose_address"

_HEADERS = {
    "User-Agent": "BillCollector/1.0",
    "Origin": _BASE,
    "Referer": _BASE,
    "Accept": "text/html, application/json, */*",
    "Accept-Language": "ro-RO,ro;q=0.9,en;q=0.8",
}
_MAX_REDIRECTS = 5
# Besides a captcha that is asked for, what shows that bot protection answered.
_PROTECTION = ("incapsula", "imperva", "cf-chl")
_PAID_COMPARED = 3
# For one check, redirects included.
_MOST_REQUESTS = 40

type Check = Callable[[Element], bool]


async def _page(response: httpx.Response) -> Element:
    try:
        text = response.content.decode("utf-8", errors="replace")
        return await asyncio.to_thread(parse, text)
    except PageError:
        raise format_changed("bad_response") from None


def _is_digis(text: str, expected: tuple[Check, ...]) -> bool:
    """Whether a page is Digi's own, whatever it names, and not one of bot protection.

    Digi's pages load a captcha nobody sees, so a page that has merely changed names one too.
    """
    marked = any(mark in text.casefold() for mark in _PROTECTION)
    try:
        page = parse(text)
    except UnreadableNumberError:
        # Unreadable rather than blocked: every page of Digi loads a captcha.
        return not marked
    if any(check(page) for check in expected):
        return True
    return not marked and not asks_captcha(page) and not names_captcha(page)


async def _send(
    ctx: Context,
    method: str,
    path: str,
    expected: tuple[Check, ...],
    refusal: Exception,
    **request: Any,
) -> httpx.Response:
    """One request. A redirect is returned; ``refusal`` is raised for a 401 or 403."""
    headers = _HEADERS | request.pop("headers", {})
    held = held_cookies(ctx.http)
    response = await send(
        ctx.http,
        method,
        _BASE + path,
        headers=headers,
        follow_redirects=False,
        own_page=lambda text: _is_digis(text, expected),
        **request,
    )
    tidy_cookies(ctx.http, held)
    if not response.has_redirect_location:
        check_refusal(response, refusal)
    return response


def _target(response: httpx.Response) -> httpx.URL:
    """Where a redirect leads, which has to be on Digi's own site."""
    try:
        target = httpx.URL(_BASE).join(response.headers["location"])
    except httpx.InvalidURL:
        raise format_changed("bad_response") from None
    if target.scheme != "https" or target.host != _HOST or target.port is not None:
        raise format_changed("host_not_allowed")
    return target


# --- signing in ---


async def _visit(
    ctx: Context,
    method: str,
    path: str,
    expected: tuple[Check, ...],
    refusal: Exception,
    **request: Any,
) -> tuple[httpx.Response | None, str]:
    """A step of the sign-in, with the redirects that concern it.

    Returns the answer and the path of the last redirect. A redirect that leads away from the
    sign-in gives no answer: it is done, and what it leads to is not asked for.
    """
    moved = ""
    for _ in range(_MAX_REDIRECTS + 1):
        response = await _send(ctx, method, path, expected, refusal, **request)
        if not response.has_redirect_location:
            return response, moved
        target = _target(response)
        moved = target.path
        if not moved.startswith("/auth/"):
            return None, moved
        method, path, request = "GET", target.raw_path.decode("ascii"), {}
    raise format_changed("bad_response")


async def _ended(response: httpx.Response | None, moved: str) -> Element:
    """The page of a step after the password, which must not be the sign-in's."""
    page = Element("[document]") if response is None else await _page(response)
    if moved == "/auth/login" or (login_form(page) and not code_page(page)):
        raise SessionExpired
    return page


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (ValueError, RecursionError):
        return None


def _success(data: Any) -> bool | None:
    """What a reply says about having worked; ``None`` if it does not say."""
    said = str(data.get("success")).casefold() if isinstance(data, dict) else ""
    if said in ("true", "1"):
        return True
    return False if said in ("false", "0") else None


def _not_done() -> ConnectorError:
    return ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "http_status")


def _captcha() -> ConnectorError:
    return ConnectorError(ErrorCategory.BLOCKED, "captcha")


def _wrong_code() -> ConnectorError:
    return ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "wrong_code")


def _unexpected_challenge() -> ConnectorError:
    return format_changed("unexpected_challenge")


def _session(ctx: Context) -> Session:
    found = cookies(ctx.http)
    if not found:
        raise format_changed()
    return {"cookies": found}


def _chosen(challenge: Challenge, name: str, reply: Reply) -> Any:
    """The entry of the state that the number of a choice stands for."""
    try:
        return challenge.state[name][int(reply)]
    except (KeyError, IndexError, TypeError, ValueError):
        raise _unexpected_challenge() from None


def _ask_channel(ctx: Context, page: Element) -> Challenge:
    places = destinations(page)
    if not places:
        raise format_changed()
    options = tuple((str(number), place.label) for number, place in enumerate(places))
    targets = [{place.name: place.value} for place in places]
    state = {"cookies": cookies(ctx.http), "targets": targets}
    return Challenge("choice", _CHANNEL, options, state, sends_code=True)


def _ask_address(ctx: Context, found: list[tuple[str, str]]) -> Challenge:
    options = tuple((str(number), label) for number, (_, label) in enumerate(found))
    state = {"cookies": cookies(ctx.http), "addresses": [value for value, _ in found]}
    return Challenge("choice", _ADDRESS, options, state)


async def _after_sign_in(ctx: Context) -> Session | Challenge:
    """Ask for the address if Digi wants one chosen, or else the sign-in is done."""
    expected = (login_form, code_page, lambda page: bool(addresses(page)), own_site)
    response, moved = await _visit(ctx, "GET", _ADDRESSES, expected, SessionExpired())
    if moved == "/auth/2fa":
        raise SessionExpired
    page = await _ended(response, moved)
    if response is None:
        return _session(ctx)
    if found := addresses(page):
        return _ask_address(ctx, found)
    if has_radios(page) or not own_site(page):
        raise format_changed()
    return _session(ctx)


async def _send_code(ctx: Context, challenge: Challenge, reply: Reply) -> Challenge:
    target = _chosen(challenge, "targets", reply)
    response, moved = await _visit(
        ctx,
        "POST",
        _SEND,
        (login_form, code_page, code_field, own_site),
        SessionExpired(),
        data={"action": "myAccount2FASend"} | target,
    )
    page = await _ended(response, moved)
    if response is not None:
        _require_sent(page)
        # The answer is not JSON; if it is after all, it may say that nothing was sent.
        if _success(_json(response)) is False:
            raise _not_done()
    state = {"cookies": cookies(ctx.http), "target": target}
    return Challenge("code", _CODE, state=state)


def _require_sent(page: Element) -> None:
    """Refuse an answer after which no code can be expected.

    The form of the answer is not known, and every error may cost a further text message: only
    a captcha, or a whole page that has no place for the code, counts against it.
    """
    if asks_captcha(page):
        raise _captcha()
    whole = any(page.find_all(tag) for tag in ("html", "head", "body"))
    if whole and not (code_field(page) or code_page(page)):
        raise format_changed()


async def _check_code(ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
    target = challenge.state.get("target")
    if not isinstance(target, dict):
        raise _unexpected_challenge()
    data = {"action": "myAccount2FAVerify"} | target | {"code": "".join(reply.split())}
    response, moved = await _visit(
        ctx,
        "POST",
        _CHECK,
        (login_form, code_page, own_site),
        _wrong_code(),
        data=data,
        accept_status={400, 422},
    )
    if moved == "/auth/2fa":
        raise _wrong_code()
    if response is None:
        await _ended(response, moved)
        raise format_changed()
    if is_html(response):
        if code_page(await _ended(response, moved)):
            raise _wrong_code()
        raise format_changed()
    worked = _success(_json(response))
    if worked is False or response.status_code in (400, 422):
        raise _wrong_code()
    if worked is None:
        raise format_changed()
    # Digi takes a code once, so whatever fails from here on must not ask for it again.
    challenge.state["code_accepted"] = True
    return await _after_sign_in(ctx)


async def _confirm(ctx: Context, challenge: Challenge, reply: Reply) -> Session:
    address = _chosen(challenge, "addresses", reply)
    response, moved = await _visit(
        ctx,
        "POST",
        _CONFIRM,
        (login_form, lambda page: bool(addresses(page)), own_site),
        SessionExpired(),
        data={"address": address, "order-btn-id": ""},
    )
    if moved == "/auth/2fa":
        raise SessionExpired
    page = await _ended(response, moved)
    if response is not None:
        _require_confirmed(response, page)
    return _session(ctx)


def _require_confirmed(response: httpx.Response, page: Element) -> None:
    """Accept an empty answer, a reply that does not say it failed, or a page of the site."""
    if not response.content.strip():
        return
    if is_html(response):
        if has_radios(page) or not own_site(page):
            raise format_changed()
        return
    data = _json(response)
    if data is None:
        raise format_changed()
    if _success(data) is False:
        raise _not_done()


# --- reading ---


class _Reader:
    """The requests of one check, which are counted and keep the session's cookies saved."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.requests = 0
        self._saved = cookies(ctx.http)

    async def read(self, method: str, path: str, expected: Check, **request: Any) -> Element:
        """A page of the signed-in site. Anything that asks to sign in ends the session."""
        for _ in range(_MAX_REDIRECTS + 1):
            self.requests += 1
            response = await _send(
                self.ctx,
                method,
                path,
                (expected, login_form, own_site),
                SessionExpired(),
                **request,
            )
            if not response.has_redirect_location:
                break
            target = _target(response)
            if target.path.startswith("/auth/"):
                raise SessionExpired
            # Only the list itself may move, such as to an address with a slash at its end.
            if method != "GET" or target.path.rstrip("/") != path:
                raise format_changed("bad_response")
            request = {"params": dict(target.params)}
        else:
            raise format_changed("bad_response")
        page = await _page(response)
        if not expected(page):
            if login_form(page):
                raise SessionExpired
            raise format_changed()
        # Only now: an answer that turns us away may hand out cookies of no use.
        if (renewed := cookies(self.ctx.http)) != self._saved:
            self.ctx.save_session({"cookies": renewed})
            self._saved = renewed
        return page

    async def details(self, bill_id: str) -> Details:
        path = f"/my-account/invoices/details?invoice_id={bill_id}"
        page = await self.read(
            "POST",
            _DETAILS,
            bill_details,
            params={"invoice_id": bill_id},
            data={"url": path, "id": bill_id},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        return await asyncio.to_thread(read_details, page)


def _agreeing(row: Row, details: Details) -> Details:
    """The details, unless they speak of another bill than the row."""
    if (details.issued, details.total) != (row.issued, row.amount):
        raise format_changed("conflicting_entries")
    return details


def _paid_bill(row: Row, number: str | None) -> BillFacts:
    return BillFacts(
        provider_bill_id=row.bill_id,
        number=number,
        issue_date=row.issued,
        due_date=row.due,
        total=row.amount,
        remaining=Money(0, row.amount.currency),
        explicitly_paid=True,
    )


def _open_bill(row: Row, details: Details) -> BillFacts:
    # Nothing left of a bill that is listed to be paid needs the word for paid as well.
    unclear = details.rest.minor <= 0 and not details.says_paid
    return BillFacts(
        provider_bill_id=row.bill_id,
        number=details.number,
        issue_date=row.issued,
        due_date=row.due,
        total=details.total,
        remaining=None if unclear else details.rest,
        provider_status=details.status,
    )


async def _compare_paid(reader: _Reader, listing: Listing) -> dict[str, str]:
    """Check paid bills against their details; the numbers of those that were.

    The newest ones show that the IDs stand beside their rows. Those that the layout does not
    prove to be paid are all compared, or the check fails: none is called paid unseen.
    """
    newest = sorted(listing.paid, key=lambda row: row.issued, reverse=True)[:_PAID_COMPARED]
    rows = {row.bill_id: row for row in (*newest, *listing.doubtful)}
    if reader.requests + len(rows) > _MOST_REQUESTS:
        raise format_changed()
    numbers = {}
    for bill_id, row in rows.items():
        details = _agreeing(row, await reader.details(bill_id))
        if details.rest.minor != 0 or not details.says_paid:
            raise format_changed("conflicting_entries")
        numbers[bill_id] = details.number
    return numbers


def _label(listing: Listing, location: str) -> str:
    name = location.removeprefix("address-").replace("_", " ").strip()
    return listing.labels.get(location) or name or location


def _snapshot(listing: Listing, bills: list[tuple[str, BillFacts]], unread: set[str]) -> Snapshot:
    """The addresses with their bills; one that was not read in full is left out."""
    found: dict[str, list[BillFacts]] = {}
    for location, bill in bills:
        if location not in unread:
            found.setdefault(location, []).append(bill)
    locations = tuple(
        LocationFacts(key, _label(listing, key), tuple(items)) for key, items in found.items()
    )
    return Snapshot(locations=locations, complete=not unread)


class DigiConnector:
    """Signs in with email, password and a code; reads the bills with the cookies of that."""

    manifest = Manifest(
        id="digi",
        name="Digi",
        hosts=frozenset({_HOST}),
        fields=(
            Field("username", "connector.digi.username", secret=False),
            Field("password", "connector.digi.password", secret=True),
        ),
        interactive_login=True,
        keeps_credentials=False,
        # A bill keeps its ID, but the key of an address is made from how it is written.
        unique_bill_ids=True,
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Sign in, sending the password once, and ask where the code should go."""
        expected = (login_form, code_page, lambda page: bool(addresses(page)), own_site)
        response, moved = await _visit(
            ctx,
            "POST",
            _LOGIN,
            expected,
            rejected(),
            data={
                "signin-input-app": "0",
                "signin-input-email": credentials["username"],
                "signin-input-password": credentials["password"],
                "signin-submit-button": "",
            },
        )
        if response is None:
            return await _after_sign_in(ctx)
        page = await _page(response)
        if login_form(page):
            if asks_captcha(page):
                raise _captcha()
            raise rejected()
        if moved == "/auth/2fa" or code_page(page):
            return _ask_channel(ctx, page)
        if found := addresses(page):
            return _ask_address(ctx, found)
        if not own_site(page):
            raise format_changed()
        return await _after_sign_in(ctx)

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Send the code where chosen, check the code, or confirm the address."""
        steps = {
            ("choice", _CHANNEL): _send_code,
            ("code", _CODE): _check_code,
            ("choice", _ADDRESS): _confirm,
        }
        step = steps.get((challenge.kind, challenge.prompt_key))
        stored = challenge.state.get("cookies")
        if step is None or not isinstance(stored, list):
            raise _unexpected_challenge()
        restore(ctx.http, stored, {_HOST})
        try:
            return await step(ctx, challenge, reply)
        finally:
            # The same question may be answered again, such as after a wrong code or to have
            # another one sent; it then carries what Digi has renewed meanwhile.
            challenge.state["cookies"] = cookies(ctx.http)

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Refuse: only the owner can sign in again."""
        raise SessionExpired

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the list of bills, every current one and the paid ones to be compared."""
        stored = session.get("cookies")
        if isinstance(stored, list):
            restore(ctx.http, stored, {_HOST})
        if not ctx.http.cookies.jar:
            raise SessionExpired
        reader = _Reader(ctx)
        invoices = await reader.read("GET", _INVOICES, bill_list)
        listing = await asyncio.to_thread(read_bills, invoices)
        bills: list[tuple[str, BillFacts]] = []
        unread: set[str] = set()
        # The current bills first: what is still owed matters most.
        for row in listing.current:
            if reader.requests >= _MOST_REQUESTS:
                unread.add(row.location)
                continue
            details = _agreeing(row, await reader.details(row.bill_id))
            bills.append((row.location, _open_bill(row, details)))
        numbers = await _compare_paid(reader, listing)
        bills += [(row.location, _paid_bill(row, numbers.get(row.bill_id))) for row in listing.paid]
        return _snapshot(listing, bills, unread)
