"""Engie Romania, through the JSON service of its mobile app.

Every reply is read strictly: what is missing or unfamiliar is an error, never "nothing owed".
The request format is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, timedelta
from decimal import Decimal, InvalidOperation
from importlib.metadata import version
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
from bill_collector.connectors.common import (
    believable,
    check_refusal,
    check_sign_in_error,
    format_changed,
    lowest,
    rejected,
    unexpired,
)
from bill_collector.connectors.http import parse_json, send
from bill_collector.domain.bills import BillFacts, LocationFacts, today_in_bucharest
from bill_collector.domain.money import Money

_HOST = "gwss.engie.ro"
_URL = f"https://{_HOST}/myservices/v1"
_CURRENCY = "RON"
_BAN = Decimal("0.01")
_DEVICE = {
    "Accept": "application/json",
    "source": "android",
    "App-Version": "2.1.11",
    "App-Build": "177",
    "OS-Version": "14",
    "OS-Platform": "android",
    "Device-Type": "phone",
    "Device-Manufacturer": "Samsung",
    "Device-Model": "SM-S926B",
    "Screen-Height": "2340",
    "Screen-Width": "1080",
    "Device-Id": "bill-collector",
    "User-Agent": f"BillCollector/{version('bill-collector')} MyENGIE/2.1.11",
}

_LOGIN = "login"
_PLACES = "placesofconsumption"
_HISTORY = "invoices/history-only"
_DETAILS = "invoices/ballance-details"  # spelled as the service spells it

_SESSION = timedelta(minutes=90)
_HISTORY_SPAN = timedelta(days=365)
# What an answer is made of. Anything beside it may be why the data is empty.
_ENVELOPE = frozenset({"error", "type", "description", "data", "errors", "domain"})
_PLACE_KEYS = frozenset({"poc_number", "pa", "address"})
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

type Row = dict[str, Any]


# --- requests ---


@dataclass(frozen=True, slots=True)
class _Client:
    """Sends the requests of one sign-in or one fetch."""

    ctx: Context
    token: str = field(default="", repr=False)

    async def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        json: Any = None,
        accept_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        headers = dict(_DEVICE)
        if self.token:
            headers |= {"Authorization": f"Bearer {self.token}"}
        if method == "GET":
            headers["Content-Type"] = "application/json"
        # A followed redirect could send the password a second time.
        return await send(
            self.ctx.http,
            method,
            f"{_URL}/{path}",
            params=params,
            headers=headers,
            data=data,
            json=json,
            accept_status=accept_status,
            follow_redirects=False,
        )

    async def read(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
    ) -> Any:
        """The data of an answer to a request with a session."""
        response = await self.call(method, path, params=params, json=json)
        check_refusal(response, SessionExpired())
        answer = _envelope(response)
        if answer["error"]:
            raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "http_status")
        unfamiliar = answer.keys() - _ENVELOPE or answer.get("errors", []) != []
        if unfamiliar or "data" not in answer:
            raise format_changed()
        return answer["data"]


def _envelope(response: httpx.Response) -> Row:
    """An answer, which always says whether it is an error."""
    answer = parse_json(response)
    if not isinstance(answer, dict) or not isinstance(answer.get("error"), bool):
        raise format_changed()
    return answer


# --- reading ---


def _objects(value: Any) -> list[Row]:
    """A list of objects and nothing else."""
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise format_changed()
    return value


def _digits(row: Row, name: str) -> str:
    """A number that has to be there, as a whole number or as its digits."""
    value = row.get(name)
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return value
    raise format_changed()


def _unpadded(row: Row, name: str) -> str:
    """A contract account or bill number; it may be a number in one answer and text in another."""
    return _digits(row, name).lstrip("0") or "0"


def _money(row: Row, name: str) -> Money:
    """A number, or a text with a decimal point, of whole bani.

    A fraction is read as a ``Decimal``, never as a float.
    """
    value = row.get(name)
    if type(value) is int:
        value = str(value)
    elif isinstance(value, Decimal):
        return believable(_bani(value))
    if not isinstance(value, str):
        raise format_changed()
    try:
        return believable(Money.parse(value, _CURRENCY, decimal="."))
    except ValueError:
        raise format_changed() from None


def _bani(value: Decimal) -> Money:
    """A fraction of the answer that is a whole number of bani."""
    try:
        rounded = value.quantize(_BAN)
    except InvalidOperation:  # too large to hold its bani
        raise format_changed() from None
    if rounded != value:
        raise format_changed()
    return Money(int(rounded.scaleb(2)), _CURRENCY)


def _date(row: Row, name: str) -> date | None:
    """A date that has to be there, though it may say nothing."""
    if name not in row:
        raise format_changed()
    value = row[name]
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise format_changed()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise format_changed() from None


def _bill(row: Row) -> BillFacts:
    number = _unpadded(row, "invoice_number")
    return BillFacts(
        provider_bill_id=number,
        number=number,
        issue_date=_date(row, "invoiced_at"),
        due_date=_date(row, "due_date"),
        total=_money(row, "total"),
        remaining=_money(row, "unpaid") if "unpaid" in row else None,
    )


@dataclass(slots=True)
class _Place:
    label: str
    partners: set[str] = field(default_factory=set)
    accounts: set[str] = field(default_factory=set)
    bills: list[BillFacts] = field(default_factory=list)


def _place_rows(value: Any) -> list[Row]:
    """The objects that look like an address, wherever the answer lists them."""
    if isinstance(value, list):
        return [row for item in value for row in _place_rows(item)]
    if not isinstance(value, dict):
        return []
    # One of the three is enough, so that a damaged address is an error and not left out.
    if value.keys() & _PLACE_KEYS:
        return [value]
    return [row for item in value.values() for row in _place_rows(item)]


def _places(data: Any) -> dict[str, _Place]:
    """The addresses by their number."""
    found: dict[str, _Place] = {}
    for row in _place_rows(data):
        key, partner = _digits(row, "poc_number"), _digits(row, "pa")
        address = row.get("address")
        label = address.get("inline") if isinstance(address, dict) else None
        if not isinstance(label, str) or not label:
            raise format_changed()
        place = found.setdefault(key, _Place(label))
        place.partners.add(partner)
        contracts = _objects(row.get("cont_contract"))
        place.accounts |= {_unpadded(item, "contract_account_number") for item in contracts}
    if not found:
        raise format_changed()
    return found


async def _read_history(client: _Client, key: str, place: _Place, today: date) -> None:
    """Add the bills of the last year, and the contract accounts they come under."""
    for partner in sorted(place.partners):
        params = {
            "startDate": (today - _HISTORY_SPAN).isoformat(),
            "endDate": today.isoformat(),
            "pa": partner,
        }
        for group in _objects(await client.read("GET", f"{_HISTORY}/{key}", params=params)):
            place.accounts.add(_unpadded(group, "contract_account_number"))
            place.bills += [_bill(row) for row in _objects(group.get("invoices"))]


@dataclass(frozen=True, slots=True)
class _Balance:
    """What the balance details say."""

    total: Money
    bills: list[tuple[str, BillFacts]]  # each unpaid bill with its contract account
    pending: bool


async def _read_balance(client: _Client, places: dict[str, _Place]) -> _Balance:
    accounts = sorted({account for place in places.values() for account in place.accounts})
    if not accounts:
        raise format_changed()
    data = await client.read("POST", _DETAILS, json={"contract_account": accounts})
    if not isinstance(data, dict):
        raise format_changed()
    bills = [
        (_unpadded(row, "contract_account"), _bill(row))
        for group in _objects(data.get("invoices"))
        for row in _objects(group.get("invoices"))
    ]
    pending = data.get("pending")
    if not isinstance(pending, list):
        raise format_changed()
    return _Balance(_money(data, "total"), bills, bool(pending))


# --- putting together ---


def _combined(one: BillFacts, other: BillFacts) -> BillFacts:
    """Two entries of one bill: what one leaves out the other may say, but not differently."""
    changes: dict[str, Any] = {}
    for name in ("issue_date", "due_date", "total", "remaining"):
        first, second = getattr(one, name), getattr(other, name)
        if first is None:
            changes[name] = second
        elif second is not None and first != second:
            raise format_changed("conflicting_entries")
    return replace(one, **changes)


def _merged(entries: Iterable[BillFacts]) -> dict[str, BillFacts]:
    found: dict[str, BillFacts] = {}
    for bill in entries:
        known = found.get(bill.provider_bill_id)
        found[bill.provider_bill_id] = bill if known is None else _combined(known, bill)
    return found


def _homes(places: dict[str, _Place], balance: _Balance) -> dict[str, str | None]:
    """The address of each bill: where the history lists it, else one with its account."""
    listed: dict[str, set[str]] = {}
    for key, place in places.items():
        for bill in place.bills:
            listed.setdefault(bill.provider_bill_id, set()).add(key)
    owned: dict[str, set[str]] = {}
    for account, bill in balance.bills:
        holders = {key for key, place in places.items() if account in place.accounts}
        owned.setdefault(bill.provider_bill_id, set()).update(holders)
    return {key: lowest(listed.get(key) or owned[key]) for key in listed.keys() | owned.keys()}


def _owed(bill: BillFacts) -> bool:
    """Whether something is, or may be, left to pay."""
    return bill.remaining is None or bill.remaining.minor > 0


def _covers(bills: Iterable[BillFacts], total: Money) -> bool:
    """Whether the amounts to pay that the bills name reach the total.

    A lower total is a credit, such as an overpayment or a credit note; only a higher one can
    hide a debt that no bill names.
    """
    amounts = (bill.remaining.minor for bill in bills if bill.remaining is not None)
    return total.minor <= sum(amount for amount in amounts if amount > 0)


def _place_balance(
    bills: list[BillFacts], total: Money, *, single: bool, complete: bool, unknown: bool
) -> Money | None:
    """The balance that may be reported for one address."""
    if single:
        # A total of nothing is not taken from an answer that is not fully understood.
        return total if complete or total.minor > 0 else None
    # Bills that are all settled owe nothing, so this also ends a balance kept for the address.
    if any(_owed(bill) for bill in bills) or unknown or not complete:
        return None
    return Money(0, _CURRENCY)


def _snapshot(places: dict[str, _Place], balance: _Balance) -> Snapshot:
    listed = [bill for place in places.values() for bill in place.bills]
    bills = _merged([*listed, *(bill for _, bill in balance.bills)])
    homes = _homes(places, balance)
    homeless = any(homes[key] is None and _owed(bill) for key, bill in bills.items())
    single = len(places) == 1
    complete = not (homeless or balance.pending)
    complete = complete and (single or _covers(bills.values(), balance.total))
    unknown = any(bill.remaining is None for bill in bills.values())
    found: dict[str, list[BillFacts]] = {key: [] for key in places}
    for key, bill in bills.items():
        home = homes[key]
        if home is not None:
            found[home].append(bill)
    locations = tuple(
        LocationFacts(
            provider_location_id=key,
            label=place.label,
            bills=tuple(found[key]),
            balance=_place_balance(
                found[key], balance.total, single=single, complete=complete, unknown=unknown
            ),
        )
        for key, place in places.items()
    )
    return Snapshot(locations=locations, complete=complete)


class EngieConnector:
    """Signs in with the email address and password of a MyENGIE account."""

    manifest = Manifest(
        id="engie",
        name="Engie Romania",
        hosts=frozenset({_HOST}),
        fields=(
            Field("username", "connector.engie.username", secret=False),
            Field("password", "connector.engie.password", secret=True),
        ),
        unique_bill_ids=True,
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Sign in, sending the password once."""
        form = {"username": credentials["username"], "password": credentials["password"]}
        response = await _Client(ctx).call("POST", _LOGIN, data=form, accept_status=(500,))
        check_sign_in_error(response, "http_status")
        check_refusal(response, rejected())
        if response.status_code == 500:
            raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "http_status")
        answer = _envelope(response)
        data = answer.get("data")
        token = data.get("token") if isinstance(data, dict) else None
        if answer["error"] or not isinstance(token, str) or not token:
            raise rejected()
        expires = ctx.now().astimezone(UTC) + _SESSION
        return {"token": token, "expires_at": expires.isoformat()}

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Refuse: this connector never asks anything."""
        raise format_changed("unexpected_challenge")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Refuse: the service turned down the renewal when it was tried."""
        raise SessionExpired

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the addresses, their bills of the last year and then what is unpaid."""
        (token,) = unexpired(ctx.now(), session, "token")
        client = _Client(ctx, token)
        places = _places(await client.read("GET", _PLACES))
        today = today_in_bucharest(ctx.now())
        for key, place in places.items():
            await _read_history(client, key, place, today)
        # Last, so that a bill issued meanwhile is an extra unpaid one, not a missing one.
        return _snapshot(places, await _read_balance(client, places))
