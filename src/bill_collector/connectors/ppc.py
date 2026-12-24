"""PPC Energie, through the SOAP service of its mobile app.

Every reply is read strictly: what is missing or unfamiliar is an error, never "nothing owed".
The request format is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import base64
import html
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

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
from bill_collector.connectors.http import is_html, is_markup, send
from bill_collector.connectors.soap import is_fault, parse_soap
from bill_collector.domain.bills import BillFacts, LocationFacts, today_in_bucharest
from bill_collector.domain.money import Money

_HOST = "myppc.ppcenergy.ro"
_URL = f"https://{_HOST}/me/rfc"
_APPLICATION = "19782da0-4f66-4c28-b40e-60d8ab39f243"  # the app's own public identifier
_CURRENCY = "RON"

_LOGIN = "GetToken"
_LOCATIONS = "ConsumptionLocationsAssociatedV2"
_BILLS = "InvoicesListV4"
_UNPAID = "OnlinePaymentsListV2"

# A session is given up a little early, and never trusted for long. A lifetime too short to
# hold both sign-in and checks is not believed.
_MARGIN = 60
_SHORTEST = 120
_LONGEST = 24 * 60 * 60
_DEFAULT_LIFETIME = 60 * 60
# A bill this many days old or younger may not be on the list of unpaid documents yet.
_LAG_DAYS = 3
_FIRST_YEAR = 2000  # an earlier issue date is a placeholder
_DATE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:T[0-9:.+Z-]*)?")

type Row = dict[str, Any]


def _format_changed(detail_key: str = "missing_fields") -> ConnectorError:
    return ConnectorError(ErrorCategory.FORMAT_CHANGED, detail_key)


# --- requests ---


@dataclass(frozen=True, slots=True)
class _Client:
    """Sends the requests of one sign-in or one fetch."""

    ctx: Context
    token: str = field(default="", repr=False)
    customer: str = field(default="", repr=False)
    sid: str = field(default_factory=lambda: str(uuid4()))

    async def call(self, operation: str, values: dict[str, str]) -> httpx.Response:
        headers = {
            "Accept": "text/xml",
            "Content-Type": "text/xml; charset=UTF-8",
            "SOAPAction": f'"{operation}"',
            "SOURCE_CHANNEL": "PPC_APP_ROM",
            "TOUCHPOINT": "app",
            "SID": self.sid,
            "TID": str(uuid4()),
            "CLIENT_IP": "127.0.0.1",
            "User-Agent": "Apache-HttpClient/4.5.5 (Java/21.0.0)",
        }
        if self.customer:
            headers["ENEL_ID"] = self.customer
        # A followed redirect could send the password a second time.
        return await send(
            self.ctx.http,
            "POST",
            _URL,
            headers=headers,
            content=_envelope(operation, values, self.token),
            accept_status={500},
            follow_redirects=False,
        )

    async def read(self, operation: str, **values: str) -> Any:
        """The content of an answer to a request with a session."""
        response = await self.call(operation, values)
        return _content(response, SessionExpired(), ErrorCategory.PROVIDER_UNAVAILABLE)


def _envelope(operation: str, values: dict[str, str], token: str) -> bytes:
    login = f"<urn:userAuthentication>{html.escape(token)}</urn:userAuthentication>"
    body = "".join(f"<{key}>{html.escape(value)}</{key}>" for key, value in values.items())
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"'
        ' xmlns:urn="urn:cros:document:types:myenel"><SOAP-ENV:Header>'
        f"<urn:applicationUuid>{_APPLICATION}</urn:applicationUuid>{login if token else ''}"
        "</SOAP-ENV:Header><SOAP-ENV:Body>"
        f"<urn:{operation}Request>{body}</urn:{operation}Request>"
        "</SOAP-ENV:Body></SOAP-ENV:Envelope>"
    ).encode()


def _content(response: httpx.Response, refusal: Exception, on_fault: ErrorCategory) -> Any:
    """What an answer holds. ``refusal`` is raised for a 401 or 403 of the service itself."""
    if response.status_code in (401, 403):
        # A web page is more likely a gateway's than an opinion about the password or session.
        if is_html(response):
            raise ConnectorError(ErrorCategory.BLOCKED, "http_status")
        raise refusal
    if response.has_redirect_location:
        raise _format_changed("bad_response")
    if is_fault(response):
        raise ConnectorError(on_fault, "soap_fault")
    if response.status_code == 500:
        raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "http_status")
    return parse_soap(response)[1]


# --- reading ---


def _field(row: Row, name: str) -> str:
    """A text that has to be there."""
    value = row.get(name)
    if not isinstance(value, str) or not value:
        raise _format_changed()
    return value


def _optional(row: Row, name: str) -> str | None:
    """A text whose element has to be there, but may say nothing."""
    if name not in row or not isinstance(row[name], str | None):
        raise _format_changed()
    return row[name] or None


def _items(value: Any) -> list[Row]:
    """The rows of a list element: empty, or ``Row`` elements and nothing else."""
    if value == "":
        return []
    if not isinstance(value, dict) or value.keys() != {"Row"}:
        raise _format_changed()
    found = value["Row"] if isinstance(value["Row"], list) else [value["Row"]]
    if not all(isinstance(item, dict) for item in found):
        raise _format_changed()
    return found


def _rows(answer: Any) -> list[Row]:
    """The rows of an answer that holds nothing else: an error beside them is not overlooked."""
    if not isinstance(answer, dict) or answer.keys() != {"Rows"}:
        raise _format_changed()
    return _items(answer["Rows"])


def _money(row: Row, name: str) -> Money:
    try:
        return Money.parse(_field(row, name), _CURRENCY, decimal=".")
    except ValueError:
        raise _format_changed() from None


def _date(value: object) -> date | None:
    """The date part, or ``None`` if there is none that can be read."""
    match = _DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        return date.fromisoformat(match[1])
    except ValueError:
        return None


def _due_date(row: Row) -> date | None:
    text = _optional(row, "maturity")
    found = _date(text)
    if text is not None and found is None:
        raise _format_changed()
    return found


@dataclass(frozen=True, slots=True)
class _Address:
    label: str
    payment_codes: set[str]


@dataclass(frozen=True, slots=True)
class _Bill:
    number: str | None
    issued: date | None
    due: date | None
    total: Money


@dataclass(frozen=True, slots=True)
class _Document:
    """An entry of the list of unpaid documents."""

    number: str | None
    due: date | None
    balance: Money
    status: str
    payment_code: str


def _issue_date(row: Row) -> date | None:
    found = _date(row.get("date"))
    return None if found is None or found.year < _FIRST_YEAR else found


def _bill(row: Row) -> tuple[str, _Bill]:
    number, due = _optional(row, "bill"), _due_date(row)
    bill = _Bill(number, _issue_date(row), due, _money(row, "amount"))
    return _field(row, "idInvoiceBill"), bill


def _document(row: Row) -> tuple[str, _Document]:
    document = _Document(
        number=_optional(row, "document"),
        due=_due_date(row),
        balance=_money(row, "balance"),
        status=_field(row, "status"),
        payment_code=_field(row, "paymentCode"),
    )
    return _field(row, "documentId"), document


def _unique[T](entries: Iterable[tuple[str, T]]) -> dict[str, T]:
    """One of each ID; entries that say different things about one are an error."""
    found: dict[str, T] = {}
    for key, entry in entries:
        if found.setdefault(key, entry) != entry:
            raise _format_changed("conflicting_entries")
    return found


def _addresses(answer: Any) -> dict[str, _Address]:
    """The addresses by ID, each with the payment codes it is listed under."""
    found: dict[str, _Address] = {}
    for group in _rows(answer):
        code = _field(group, "paymentCode")
        if "consumptionLocations" not in group:
            raise _format_changed()
        for row in _items(group["consumptionLocations"]):
            key = _field(row, "idConsumptionLocation")
            address = found.setdefault(key, _Address(_field(row, "address"), set()))
            address.payment_codes.add(code)
    return found


def _documents(answer: Any) -> dict[str, _Document]:
    entries = []
    for client in _rows(answer):
        if "documentList" not in client:
            raise _format_changed()
        # Beside an empty list, anything else may be why it is empty.
        beside = client.keys() - {"documentList", "clientCode", "clientName"}
        if client["documentList"] == "" and beside:
            raise _format_changed()
        entries += [_document(row) for row in _items(client["documentList"])]
    return _unique(entries)


# --- putting together ---


def _listed_bill(
    key: str, bill: _Bill, document: _Document | None, today: date, *, complete: bool
) -> BillFacts:
    """A bill of the invoice list, with what the unpaid list says about it.

    Not being on that list means paid, unless the bill may be too new to be on it, or the list
    holds a document that could not be placed and so may not be understood.
    """
    remaining, status = None, None
    if document is not None:
        remaining, status = document.balance, document.status
    elif complete and bill.issued is not None and (today - bill.issued).days > _LAG_DAYS:
        remaining = Money(0, _CURRENCY)
    return BillFacts(
        provider_bill_id=key,
        number=bill.number,
        issue_date=bill.issued,
        due_date=bill.due,
        total=bill.total,
        remaining=remaining,
        provider_status=status,
    )


def _unlisted_bill(key: str, document: _Document) -> BillFacts:
    """An unpaid document for which the invoice lists have no bill."""
    return BillFacts(
        provider_bill_id=key,
        number=document.number,
        issue_date=None,
        due_date=document.due,
        total=None,
        remaining=document.balance,
        provider_status=document.status,
    )


def _home(addresses: dict[str, _Address], payment_code: str) -> str | None:
    """The address with the lowest ID among those with this payment code."""
    found = (key for key, item in addresses.items() if payment_code in item.payment_codes)
    # Shorter first, so that numbers are compared as numbers.
    return min(found, key=lambda key: (len(key), key), default=None)


def _snapshot(
    addresses: dict[str, _Address],
    listed: dict[str, list[tuple[str, _Bill]]],
    documents: dict[str, _Document],
    today: date,
) -> Snapshot:
    bills = _unique(entry for entries in listed.values() for entry in entries)
    unbilled = {
        key: _home(addresses, document.payment_code)
        for key, document in documents.items()
        if key not in bills
    }
    complete = None not in unbilled.values()
    found: dict[str, list[BillFacts]] = {key: [] for key in addresses}
    placed: set[str] = set()
    for location, entries in listed.items():
        for key, bill in entries:
            if key not in placed:
                placed.add(key)
                document = documents.get(key)
                facts = _listed_bill(key, bill, document, today, complete=complete)
                found[location].append(facts)
    for key, home in unbilled.items():
        if home is not None:
            found[home].append(_unlisted_bill(key, documents[key]))
    locations = tuple(
        LocationFacts(
            provider_location_id=key,
            label=address.label,
            bills=tuple(found[key]),
            # A document that has no address may be owed here.
            balance=Money(0, _CURRENCY) if complete and not found[key] else None,
        )
        for key, address in addresses.items()
    )
    return Snapshot(locations=locations, complete=complete)


# --- sessions ---


def _lifetime(value: object) -> int:
    """How many seconds to use a token that the service says lasts ``value`` seconds."""
    if not isinstance(value, str) or not (value.isascii() and value.isdigit()):
        return _DEFAULT_LIFETIME
    try:
        seconds = int(value)
    except ValueError:  # more digits than Python converts
        return _DEFAULT_LIFETIME
    return _DEFAULT_LIFETIME if seconds < _SHORTEST else min(seconds - _MARGIN, _LONGEST)


def _session(answer: Any, now: datetime, sid: str) -> Session:
    """The session a sign-in answer gives; without one the sign-in was refused."""
    if isinstance(answer, dict) and "Rows" in answer and answer.keys() != {"Rows"}:
        raise _format_changed()
    try:
        row = _rows(answer)[0]
        token, customer = _field(row, "access_token"), _field(row, "enelid")
    except (ConnectorError, IndexError):
        raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "rejected") from None
    expires = now.astimezone(UTC) + timedelta(seconds=_lifetime(row.get("expires_in")))
    return {"token": token, "customer": customer, "sid": sid, "expires_at": expires.isoformat()}


def _signed_in(ctx: Context, session: Session) -> _Client:
    """A client for a stored session that is still good; nothing is sent to find out."""
    try:
        expired = ctx.now() >= datetime.fromisoformat(session["expires_at"])
        token, customer, sid = session["token"], session["customer"], session["sid"]
    except (KeyError, TypeError, ValueError):
        raise SessionExpired from None
    if expired:
        raise SessionExpired
    return _Client(ctx, token, customer, sid)


class PpcConnector:
    """Signs in with the email address and password of a myPPC account."""

    manifest = Manifest(
        id="ppc",
        name="PPC Energie",
        hosts=frozenset({_HOST}),
        fields=(
            Field("username", "connector.ppc.username", secret=False),
            Field("password", "connector.ppc.password", secret=True),
        ),
        unique_bill_ids=True,
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Sign in, sending the password once."""
        pair = f"{credentials['username']}:{credentials['password']}".encode()
        values = {"userAuthentication": base64.b64encode(pair).decode()}
        client = _Client(ctx)
        response = await client.call(_LOGIN, values)
        # Words with a 500 may be a refused password; an empty or a web page is an outage.
        if response.status_code == 500 and response.content.strip() and not is_markup(response):
            raise ConnectorError(ErrorCategory.ACTION_REQUIRED, "soap_fault")
        refusal = ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "rejected")
        # A fault may mean a refused password, which must not be sent again.
        answer = _content(response, refusal, ErrorCategory.ACTION_REQUIRED)
        return _session(answer, ctx.now(), client.sid)

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Refuse: this connector never asks anything."""
        raise _format_changed("unexpected_challenge")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Refuse: the service gives no way to renew a session."""
        raise SessionExpired

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the addresses, their bills and then what is unpaid."""
        client = _signed_in(ctx, session)
        addresses = _addresses(await client.read(_LOCATIONS))
        listed = {}
        for key in addresses:
            answer = await client.read(_BILLS, idConsumptionLocation=key)
            listed[key] = [_bill(row) for row in _rows(answer)]
        # Last, so that a bill issued meanwhile is an extra unpaid document, not a paid bill.
        documents = _documents(await client.read(_UNPAID))
        return _snapshot(addresses, listed, documents, today_in_bucharest(ctx.now()))
