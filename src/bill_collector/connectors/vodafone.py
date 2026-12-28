"""Vodafone Romania, through the service behind its website.

The owner signs in with a browser and pastes the two tokens it holds; the password is never
asked for. Each renewal replaces both. Vodafone remembers the selected service for each session
and answers for that one only, so each billing account needs a sign-in of its own, and a
service is never selected from here.

Vodafone's ``leftToPay`` and ``paymentStatus`` do not say whether a bill is paid: what is owed
is the balance of the account, which is counted from the newest bill back.

The request formats, field names and the shape of the pasted tokens are adapted from
RazvanR1/Vodafone (MIT); see THIRD_PARTY_NOTICES.md.
"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from typing import Any

import httpx

from bill_collector.connectors.base import (
    Challenge,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Manifest,
    Reply,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.common import bani, believable, check_refusal, format_changed
from bill_collector.connectors.http import is_html, parse_json, send
from bill_collector.domain.bills import BillFacts, LocationFacts, today_in_bucharest
from bill_collector.domain.money import Money

_HOST = "authprime.vodafone.ro"
_BASE = f"https://{_HOST}"
_REFRESH = "/dxl-aws-sso/refresh/shopcbuweb"
_USERINFO = "/dxl-shop-cbu-customer/userinfo"
_ROLES = "/dxl-identity-selector/contact-roles?skipCache=true"
_BILLS = "/dxl-ebill/api/customerBill"
_HEADERS = {
    "User-Agent": "BillCollector/1.0",
    "Origin": "https://www.vodafone.ro",
    "Referer": "https://www.vodafone.ro/",
    "Accept": "application/json",
    "Accept-Language": "ro-RO,ro;q=0.9,en;q=0.8",
    "Content-Type": "application/json",
}

_UNIT = "lei"
_AMOUNTS = ("amountDue", "leftToPay")
_CURRENCY = "RON"
# A bill this many days old or younger may not be in the balance yet.
_LAG_DAYS = 3
# A service gets about a bill a month. Each new one is one more way to split the balance, so
# far more of them than that are not believed.
_MOST_NEW = 10
_FIRST_YEAR = 2000  # an earlier issue date is a placeholder
# What can stand in a header as it is.
_TOKEN = re.compile(r"[!-~]+")
_NUMBER = re.compile(r"[0-9]+")
_ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9:.+Z-]+)?")
_DOTTED = re.compile(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})")

type Row = dict[str, Any]


# --- requests ---


async def _call(ctx: Context, method: str, path: str, **request: Any) -> httpx.Response:
    headers = _HEADERS | request.pop("headers", {})
    # A followed redirect could pass the tokens on.
    return await send(
        ctx.http, method, _BASE + path, headers=headers, follow_redirects=False, **request
    )


async def _read(ctx: Context, access: str, path: str, **request: Any) -> Any:
    """The answer to a request with a session."""
    headers = {"Authorization": f"Bearer {access}"}
    response = await _call(ctx, "GET", path, headers=headers, **request)
    check_refusal(response, SessionExpired())
    return parse_json(response)


def _pair(data: Any) -> Session | None:
    """The two tokens, directly or inside ``baseSSO``; ``None`` if they are not both there."""
    if isinstance(data, dict):
        data = data.get("baseSSO", data)
    if not isinstance(data, dict):
        return None
    found = {"access": data.get("accessToken"), "refresh": data.get("refreshToken")}
    if not all(isinstance(value, str) and _TOKEN.fullmatch(value) for value in found.values()):
        return None
    return found


async def _renew(ctx: Context, session: Session, refusal: Exception) -> Session:
    """Exchange the pair, which works once, and save the new one before anything else."""
    body = {"accessToken": session["access"], "refreshToken": session["refresh"]}
    response = await _call(ctx, "POST", _REFRESH, json=body, accept_status={400})
    if response.status_code == 400 and not is_html(response):
        raise refusal
    check_refusal(response, refusal)
    pair = _pair(parse_json(response))
    if pair is None:
        raise format_changed()
    renewed = {**session, **pair}
    ctx.save_session(renewed)
    return renewed


# --- reading ---


def _account_number(value: Any) -> str | None:
    """The number of a billing account, as digits."""
    if type(value) is int and value >= 0:
        return str(value)
    return value if isinstance(value, str) and _NUMBER.fullmatch(value) else None


async def _selected(ctx: Context, access: str) -> str:
    """The billing account that the session answers for."""
    answer = await _read(ctx, access, _USERINFO)
    found = _account_number(answer.get("vfOdsBan")) if isinstance(answer, dict) else None
    if found is None:
        raise format_changed()
    return found


async def _check_selected(ctx: Context, access: str, account: str) -> None:
    if await _selected(ctx, access) != account:
        raise ConnectorError(ErrorCategory.ACTION_REQUIRED, "other_service")


async def _other_accounts(ctx: Context, access: str, account: str) -> tuple[str, ...] | None:
    """The other billing accounts of the login; ``None`` if that cannot be told.

    The bills do not depend on it, so a refusal, an unfamiliar answer or an outage there is not
    an error. Too many requests and bot protection still are.
    """
    try:
        roles = await _read(ctx, access, _ROLES)
    except SessionExpired:
        return None
    except ConnectorError as error:
        if error.category not in (
            ErrorCategory.FORMAT_CHANGED,
            ErrorCategory.PROVIDER_UNAVAILABLE,
        ):
            raise
        return None
    if not isinstance(roles, list):
        return None
    found: dict[str, None] = {}
    for role in roles:
        kind = role.get("entityClass") if isinstance(role, dict) else None
        if not isinstance(kind, str):
            return None
        if kind.casefold() != "ban":
            continue
        ban = role.get("ban")
        number = _account_number(ban.get("crmBanFaId")) if isinstance(ban, dict) else None
        if number is None:
            return None
        found[number] = None
    # A list without the account that is being read is not what it is taken for.
    if account not in found:
        return None
    return tuple(number for number in found if number != account)


def _money(part: Any) -> Money:
    """An amount in lei: a number, or a text with a decimal point, of whole bani."""
    if not isinstance(part, dict) or part.get("unit") != _UNIT:
        raise format_changed()
    value = part.get("value")
    if isinstance(value, Decimal):
        return believable(bani(value, _CURRENCY))
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        raise format_changed()
    try:
        return believable(Money.parse(value, _CURRENCY, decimal="."))
    except ValueError:
        raise format_changed() from None


def _date(value: Any) -> date:
    """The day in Romania, written as ISO 8601 or as day.month.year."""
    if not isinstance(value, str):
        raise format_changed()
    try:
        if dotted := _DOTTED.fullmatch(value):
            day, month, year = map(int, dotted.groups())
            return date(year, month, day)
        if not _ISO.fullmatch(value):
            raise format_changed()
        moment = datetime.fromisoformat(value)
        return moment.date() if moment.utcoffset() is None else today_in_bucharest(moment)
    except (ValueError, OverflowError):
        raise format_changed() from None


def _text(value: Any) -> str:
    """An ID or number that has to be there, as a text or a whole number."""
    if type(value) is int:
        return str(value)
    if not isinstance(value, str) or not value:
        raise format_changed()
    return value


@dataclass(frozen=True, slots=True)
class _Bill:
    key: str
    number: str
    issued: date
    due: date | None
    total: Money | None  # None until Vodafone says the amount of a new bill.
    left: Money | None  # None exactly when the total is.
    balance: Money


def _bill(row: Any) -> _Bill:
    if not isinstance(row, dict) or "paymentDueDate" not in row:
        raise format_changed()
    account = row.get("financialAccount")
    entries = account.get("accountBalance") if isinstance(account, dict) else None
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise format_changed()
    issued = _date(row.get("billDate"))
    if issued.year < _FIRST_YEAR:
        raise format_changed()
    due = row["paymentDueDate"]
    # A bill may be listed before its amount is known: both fields are there, and null.
    unsaid = all(name in row and row[name] is None for name in _AMOUNTS)
    total, left = (None if unsaid else _money(row.get(name)) for name in _AMOUNTS)
    return _Bill(
        key=_text(row.get("id")),
        number=_text(row.get("billNo")),
        issued=issued,
        due=None if due in (None, "") else _date(due),
        total=total,
        left=left,
        balance=_money(entries[0].get("amount")),
    )


def _bills(answer: Any) -> list[_Bill]:
    """One bill of each ID, all with one balance, which ``leftToPay`` agrees with."""
    if not isinstance(answer, list):
        raise format_changed()
    found: dict[str, _Bill] = {}
    for bill in map(_bill, answer):
        if found.setdefault(bill.key, bill) != bill:
            raise format_changed("conflicting_entries")
    if len({bill.balance for bill in found.values()}) > 1:
        raise format_changed("conflicting_entries")
    for bill in found.values():
        if bill.total is None or bill.left is None:
            continue
        expected = min(bill.total.minor, bill.balance.minor)
        allowed = {expected, max(0, expected)} if bill.balance.minor < 0 else {expected}
        if bill.left.minor not in allowed:
            raise format_changed("conflicting_entries")
    return list(found.values())


# --- putting together ---


def _split(
    bills: list[_Bill], balance: int, totals: dict[str, int | None]
) -> tuple[dict[str, int | None], bool]:
    """A positive balance counted from the newest bill back, each bill taken as its total.

    Also whether that is exact: the balance runs out at the end of a bill, with nothing over.
    A total of ``None`` may be any amount from 0 up: what depends on it is ``None``, and the
    result counts as exact if the balance reaches such a bill, as some amount would make it so.
    """
    found: dict[str, int | None] = {}
    exact, open_ended = True, False
    newest_first = sorted(bills, key=lambda bill: bill.issued, reverse=True)
    for _, group in groupby(newest_first, key=lambda bill: bill.issued):
        same_day = list(group)
        # An amount that is not known is counted as 0, which leaves the most for the rest.
        day = {bill.key: totals[bill.key] for bill in same_day}
        owed = [total for total in day.values() if total is not None and total > 0]
        # Which of several bills of one day is the newest is not known.
        unsure = len(owed) > 1 and 0 < balance < sum(owed)
        open_ended = open_ended or (None in day.values() and balance > 0)
        for bill in same_day:
            total = day[bill.key]
            if total is None:
                found[bill.key] = None if open_ended else 0
                continue
            if unsure and total > 0:
                found[bill.key] = None
                continue
            # A credit note is already part of the balance, so it takes and adds nothing.
            part = min(total, balance)
            found[bill.key] = part
            exact = exact and part in (total, 0)
            balance -= max(part, 0)
            # Any of these could get less, down to nothing, after a larger unknown amount.
            if open_ended and total > 0 and part != 0:
                found[bill.key] = None
        if unsure:
            balance, exact = 0, False
    return found, open_ended or (exact and balance == 0)


def _missing(bills: list[_Bill], recent: set[str]) -> set[frozenset[str]]:
    """Which bills the balance may not include yet: the newest one, the newest two and so on.

    Of the bills of one day either may be the newer, so both orders are taken.
    """
    found: set[frozenset[str]] = set()
    for listed in (bills, bills[::-1]):
        newest_first = sorted(
            (bill for bill in listed if bill.key in recent),
            key=lambda bill: bill.issued,
            reverse=True,
        )
        keys = [bill.key for bill in newest_first]
        found |= {frozenset(keys[:count]) for count in range(1, len(keys) + 1)}
    return found


def _remaining(bills: list[_Bill], balance: int, today: date) -> tuple[dict[str, int | None], bool]:
    """What is left of each bill, in bani; ``None`` if that cannot be told.

    Also whether the balance may be older than a bill of unknown amount. A bill of the last
    days may or may not be in the balance, so it is counted with and without, and only what
    comes out the same is known. A balance that no leaving out makes exact has them all.
    """
    recent = {bill.key for bill in bills if (today - bill.issued).days <= _LAG_DAYS}
    if len(recent) > _MOST_NEW:
        raise format_changed("bad_response")
    if balance <= 0:
        return {bill.key: None if bill.key in recent else 0 for bill in bills}, bool(recent)
    totals = {bill.key: None if bill.total is None else bill.total.minor for bill in bills}
    unsaid = {key for key, total in totals.items() if total is None}
    # More than all the bills: each is owed in full, and the balance says that there is more.
    owed = sum(total for total in totals.values() if total is not None and total > 0)
    if not unsaid and balance > owed:
        return dict(totals), False
    whole, exact = _split(bills, balance, totals)
    # Whether a sum holds a credit note, or one of two bills of a day, cannot be told. Then a
    # balance beside a new bill without an amount is not taken to have that bill in it.
    credited = any(total is not None and total < 0 for total in totals.values())
    others: list[dict[str, int | None]] = []
    older = False  # Whether the balance may be from before some of the recent bills.
    withheld = False  # The same, of a bill without an amount.
    for keys in _missing(bills, recent):
        found, fits = _split(bills, balance, totals | dict.fromkeys(keys, 0))
        others.append(found)
        if unsaid & keys:
            fits = fits or credited or None in found.values()
            withheld = withheld or fits
        older = older or fits
    # The usual case: the balance is the newest bills, and could not be any without them. A
    # new bill without an amount needs only the second half.
    if not older and (exact or unsaid & recent):
        return whole, False
    differ = {key for key in whole for other in others if other[key] != whole[key]}
    left = {key: None if key in differ else value for key, value in whole.items()}
    return left, withheld or bool(differ)


def _location(account: str, bills: list[_Bill], today: date) -> LocationFacts:
    balance = bills[0].balance
    remaining, lagging = _remaining(bills, balance.minor, today)
    return LocationFacts(
        provider_location_id=account,
        label=f"…{account[-4:]}",
        bills=tuple(
            BillFacts(
                provider_bill_id=bill.key,
                number=bill.number,
                issue_date=bill.issued,
                due_date=bill.due,
                total=bill.total,
                remaining=None if (left := remaining[bill.key]) is None else Money(left, _CURRENCY),
            )
            for bill in bills
        ),
        # One that may be older than a bill must not stand in for what is left of it.
        balance=None if lagging else balance,
    )


# --- the connector ---


def _pasted(reply: Reply) -> Session:
    try:
        pair = _pair(json.loads(reply))
    except (ValueError, RecursionError):
        pair = None
    if pair is None:
        raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "not_the_text")
    return pair


def _stored(session: Session, *names: str) -> tuple[str, ...]:
    """These values of a stored session."""
    values = tuple(session.get(name) for name in names)
    if not all(isinstance(value, str) and value for value in values):
        raise SessionExpired
    return tuple(map(str, values))


class VodafoneConnector:
    """Signs in with the tokens of a browser session, one for each billing account."""

    manifest = Manifest(
        id="vodafone",
        name="Vodafone",
        hosts=frozenset({_HOST}),
        fields=(),
        interactive_login=True,
        keep_alive=timedelta(minutes=30),
        unique_bill_ids=True,
        unique_locations=True,
        instructions_key="connector.vodafone.paste_steps",
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Ask for the copied text, without a request."""
        return Challenge("paste", "connector.vodafone.paste_tokens")

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Renew the pasted pair at once and see which billing account it answers for."""
        if challenge.kind != "paste":
            raise format_changed("unexpected_challenge")
        refused = ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "tokens_refused")
        session = await _renew(ctx, _pasted(reply), refused)
        try:
            account = await _selected(ctx, session["access"])
        except SessionExpired:
            raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "copy_used") from None
        except ConnectorError as error:
            # The renewal spent the copy, and nothing is stored before the sign-in is done.
            raise ConnectorError(error.category, "copy_used") from None
        return {**session, "account": account}

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Exchange both tokens."""
        _stored(session, "access", "refresh")
        return await _renew(ctx, session, SessionExpired())

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the bills of the account signed in for, and which others the login has."""
        access, _, account = _stored(session, "access", "refresh", "account")
        await _check_selected(ctx, access, account)
        others = await _other_accounts(ctx, access, account)
        answer = await _read(ctx, access, _BILLS, params={"banId": account})
        # Again: another service may have been selected while the bills were read.
        await _check_selected(ctx, access, account)
        bills = _bills(answer)
        if not bills:
            # Nothing says what is owed.
            return Snapshot(locations=(), complete=False, other_accounts=others, service=account)
        location = _location(account, bills, today_in_bucharest(ctx.now()))
        return Snapshot(
            locations=(location,), complete=True, other_accounts=others, service=account
        )
