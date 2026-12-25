"""The PPC connector, against invented replies. Nothing here was sent by the provider."""

import base64
import logging
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from xml.sax.saxutils import escape

import httpx
import pytest
from contract import NOW, ConnectorContract, Harness
from defusedxml.ElementTree import fromstring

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
from bill_collector.connectors.ppc import PpcConnector
from bill_collector.connectors.registry import REAL, Registry
from bill_collector.domain.bills import BillFacts
from bill_collector.domain.money import Money

USER = "owner@example.test"
PASSWORD = "Invented<&>Passw0rd"  # noqa: S105 - not a real one
TOKEN = "invented-token-0001"  # noqa: S105 - not a real one
CUSTOMER = "invented-customer-7"
PAYMENT = "990001"
STREET = "1 Invented Street, Faketown"
NAME = "Ion Inventatu"

Row = dict[str, Any]
LOGIN = "GetToken"
ADDRESSES = "ConsumptionLocationsAssociatedV2"
BILLS = "InvoicesListV4"
UNPAID = "OnlinePaymentsListV2"


def xml(value: Any) -> str:
    """A dict as elements; a list repeats its element; ``None`` is nil."""
    if not isinstance(value, dict):
        return escape(value)
    parts = []
    for name, item in value.items():
        for one in item if isinstance(item, list) else [item]:
            if one is None:
                parts.append(f'<{name} xsi:nil="true"/>')
            else:
                parts.append(f"<{name}>{xml(one)}</{name}>")
    return "".join(parts)


def envelope(body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:n="urn:example">'
        f"<s:Body>{body}</s:Body></s:Envelope>"
    )


def reply(content: Any, status: int = 200) -> httpx.Response:
    body = envelope(f"<n:Response>{xml(content)}</n:Response>")
    return httpx.Response(status, content=body.encode(), headers={"content-type": "text/xml"})


def fault(status: int, text: str = f"refused {NAME}") -> httpx.Response:
    body = envelope(f"<s:Fault><faultstring>{escape(text)}</faultstring></s:Fault>")
    return httpx.Response(status, content=body.encode())


def rows(items: list[Row]) -> Row:
    return {"Rows": {"Row": items} if items else ""}


def bill(number: int, **changes: Any) -> Row:
    row = {
        "idInvoiceBill": f"700{number}",
        "bill": f"PPCX{number}",
        "date": "2026-01-10T00:00",
        "maturity": "2026-02-10T00:00",
        "amount": "1,234.50",
        "currentAmount": "9999.99",
        "paymentCode": PAYMENT,
    }
    return row | changes


def document(number: int, **changes: Any) -> Row:
    row = {
        "documentId": f"700{number}",
        "document": f"DOC{number}",
        "maturity": "2026-02-20T00:00",
        "balance": "100.05",
        "status": "Neachitata",
        "paymentCode": PAYMENT,
    }
    return row | changes


def address(number: int, **changes: Any) -> Row:
    row = {"idConsumptionLocation": f"55{number}", "address": f"{number} Invented Street, Faketown"}
    return row | changes


def group(addresses: list[Row], code: str = PAYMENT) -> Row:
    return {"paymentCode": code, "consumptionLocations": {"Row": addresses} if addresses else ""}


class Provider:
    """The provider's side; each attribute is what one request is answered with."""

    def __init__(self) -> None:
        self.token: Row = {"access_token": TOKEN, "enelid": CUSTOMER, "expires_in": "3600"}
        self.addresses: Any = rows([group([address(1), address(2)])])
        self.bills: dict[str, Any] = {
            "551": rows([bill(n) for n in range(1, 8)]),
            "552": rows([bill(n) for n in range(8, 13)]),
        }
        self.unpaid: Any = rows([{"clientName": NAME, "documentList": {"Row": [document(3)]}}])
        self.calls: list[str] = []

    def list_unpaid(self, *documents: Row) -> None:
        listed = {"Row": list(documents)} if documents else ""
        self.unpaid = rows([{"documentList": listed}])

    def handle(self, request: httpx.Request) -> httpx.Response:
        operation = request.headers["soapaction"].strip('"')
        self.calls.append(operation)
        if operation == LOGIN:
            given = fromstring(request.content).findtext(".//userAuthentication")
            if base64.b64decode(given or "").decode() != f"{USER}:{PASSWORD}":
                return httpx.Response(401)
            return reply(rows([self.token]))
        if operation == ADDRESSES:
            return reply(self.addresses)
        if operation == UNPAID:
            return reply(self.unpaid)
        assert operation == BILLS
        number = fromstring(request.content).findtext(".//idConsumptionLocation")
        return reply(self.bills[number or ""])


class Served(PpcConnector):
    def __init__(self) -> None:
        self.provider = Provider()


class TestPpc(ConnectorContract):
    supports_refresh = False
    fetch_rotates_tokens = False

    def connector(self) -> Connector:
        return Served()

    def credentials(self) -> Credentials:
        return {"username": USER, "password": PASSWORD}

    def wrong_credentials(self) -> Credentials:
        return {"username": USER, "password": "wrong"}

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        assert isinstance(connector, Served)
        return connector.provider.handle(request)

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    def issued_token(self, response: httpx.Response) -> str | None:
        return TOKEN if TOKEN.encode() in response.content else None


def start() -> tuple[Served, Harness]:
    connector = Served()
    return connector, Harness(connector, connector.provider.handle)


def log_in(harness: Harness) -> Session:
    credentials = {"username": USER, "password": PASSWORD}
    session = harness.run(lambda ctx: harness.connector.login(ctx, credentials))
    assert not isinstance(session, Challenge)
    return session


def fetch(harness: Harness, session: Session) -> Snapshot:
    return harness.run(lambda ctx: harness.connector.fetch(ctx, session))


def read(change: Callable[[Provider], object] = lambda provider: None) -> Snapshot:
    connector, harness = start()
    change(connector.provider)
    return fetch(harness, log_in(harness))


def bills_of(snapshot: Snapshot) -> dict[str, BillFacts]:
    every = [item for location in snapshot.locations for item in location.bills]
    assert len({item.provider_bill_id for item in every}) == len(every)
    return {item.provider_bill_id: item for item in every}


def refused(action: Callable[[], object]) -> ErrorCategory:
    with pytest.raises(ConnectorError) as caught:
        action()
    text = "".join(traceback.format_exception(caught.value))
    for secret in (USER, PASSWORD, TOKEN, CUSTOMER, NAME, STREET, "PPCX", "DOC", "myppc.ppc"):
        assert secret not in str(caught.value)
    for secret in (NAME, "PPCX1", "DOC3"):
        assert secret not in text
    return caught.value.category


def format_changed(change: Callable[[Provider], object]) -> None:
    assert refused(lambda: read(change)) is ErrorCategory.FORMAT_CHANGED


# --- the manifest and the requests ---


def test_manifest_and_registry() -> None:
    manifest = PpcConnector.manifest
    assert (manifest.id, manifest.name) == ("ppc", "PPC Energie")
    assert manifest.hosts == {"myppc.ppcenergy.ro"}
    assert [(item.name, item.secret) for item in manifest.fields] == [
        ("username", False),
        ("password", True),
    ]
    assert not manifest.interactive_login and manifest.keep_alive is None
    assert REAL["ppc"] is PpcConnector
    assert Registry(enable_simulated=False, providers=["ppc"]).offers("ppc")


def test_requests_are_those_of_the_app() -> None:
    _, harness = start()
    fetch(harness, log_in(harness))
    operations = [item.headers["soapaction"].strip('"') for item in harness.requests]
    # The unpaid list comes last, so that a new bill cannot look paid.
    assert operations == [LOGIN, ADDRESSES, BILLS, BILLS, UNPAID]
    for request in harness.requests:
        assert (request.method, str(request.url)) == ("POST", "https://myppc.ppcenergy.ro/me/rfc")
        assert request.headers["source_channel"] == "PPC_APP_ROM"
        assert request.headers["touchpoint"] == "app"
        assert request.headers["content-type"] == "text/xml; charset=UTF-8"
        assert b"19782da0-4f66-4c28-b40e-60d8ab39f243" in request.content
    first, *others = harness.requests
    assert "enel_id" not in first.headers and b"Header><urn:userAuth" not in first.content
    assert all(item.headers["enel_id"] == CUSTOMER for item in others)
    assert all(TOKEN.encode() in item.content for item in others)
    pair = base64.b64encode(f"{USER}:{PASSWORD}".encode())
    assert [pair in item.content for item in harness.requests] == [True, False, False, False, False]
    assert len({item.headers["tid"] for item in harness.requests}) == len(harness.requests)
    assert len({item.headers["sid"] for item in harness.requests}) == 1


# --- sessions ---


@pytest.mark.parametrize(
    ("given", "seconds"),
    [
        ("3600", 3540),
        ("86400", 86340),
        ("86460", 86400),
        ("999999999999999999", 86400),
        ("120", 60),
        ("119", 3600),
        ("30", 3600),
        ("0", 3600),
        (None, 3600),
        ("", 3600),
        ("soon", 3600),
        ("-5", 3600),
        ("1.5", 3600),
        ("9" * 5000, 3600),
    ],
)
def test_how_long_a_session_lasts(given: str | None, seconds: int) -> None:
    connector, harness = start()
    if given is None:
        del connector.provider.token["expires_in"]
    else:
        connector.provider.token["expires_in"] = given
    session = log_in(harness)
    assert session.pop("sid")
    assert session == {
        "token": TOKEN,
        "customer": CUSTOMER,
        "expires_at": (NOW + timedelta(seconds=seconds)).isoformat(),
    }


LASTING = "2026-03-16T00:00:00+00:00"


@pytest.mark.parametrize(
    "session",
    [
        {"token": TOKEN, "customer": CUSTOMER, "sid": "s", "expires_at": NOW.isoformat()},
        {"token": TOKEN, "customer": CUSTOMER, "sid": "s", "expires_at": "2026-03-15T11:59:00Z"},
        {"token": TOKEN, "customer": CUSTOMER, "sid": "s", "expires_at": "2026-03-16T00:00:00"},
        {"token": TOKEN, "customer": CUSTOMER, "sid": "s", "expires_at": "later"},
        {"token": TOKEN, "customer": CUSTOMER, "sid": "s"},
        {"customer": CUSTOMER, "sid": "s", "expires_at": LASTING},
        {"token": TOKEN, "sid": "s", "expires_at": LASTING},
        {"token": TOKEN, "customer": CUSTOMER, "expires_at": LASTING},
    ],
    ids=["now", "past", "no zone", "unreadable", "no time", "no token", "no customer", "no sid"],
)
def test_an_old_session_is_not_sent(session: Session) -> None:
    _, harness = start()
    with pytest.raises(SessionExpired):
        fetch(harness, session)
    assert not harness.requests


def test_refresh_sends_nothing() -> None:
    _, harness = start()
    session = log_in(harness)
    with pytest.raises(SessionExpired):
        harness.run(lambda ctx: harness.connector.refresh(ctx, session))
    assert len(harness.requests) == 1


def test_there_is_no_question_to_answer() -> None:
    _, harness = start()
    challenge = Challenge("code", "connector.ppc.password")
    assert (
        refused(lambda: harness.run(lambda ctx: harness.connector.answer(ctx, challenge, "1")))
        is ErrorCategory.FORMAT_CHANGED
    )
    assert not harness.requests


def answering(response: httpx.Response) -> Harness:
    return Harness(PpcConnector(), lambda request: response)


HTML = "<!DOCTYPE html><html><body>Access denied</body></html>"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("body", "category"),
    [
        ({}, ErrorCategory.INVALID_CREDENTIALS),
        ({"text": "denied"}, ErrorCategory.INVALID_CREDENTIALS),
        ({"json": {"error": "no"}}, ErrorCategory.INVALID_CREDENTIALS),
        (
            {"content": envelope("<r/>"), "headers": {"content-type": "text/html"}},
            ErrorCategory.INVALID_CREDENTIALS,
        ),
        ({"html": HTML}, ErrorCategory.BLOCKED),
        ({"text": HTML}, ErrorCategory.BLOCKED),
        ({"html": "<h1>Forbidden</h1>"}, ErrorCategory.BLOCKED),
    ],
    ids=["empty", "text", "json", "soap", "page", "unlabelled page", "labelled fragment"],
)
def test_a_refusal(status: int, body: dict[str, Any], category: ErrorCategory) -> None:
    harness = answering(httpx.Response(status, **body))
    assert refused(lambda: log_in(harness)) is category
    assert len(harness.requests) == 1
    connector, working = start()
    session = log_in(working)
    working.handler = lambda request: httpx.Response(status, **body)
    if category is ErrorCategory.BLOCKED:
        assert refused(lambda: fetch(working, session)) is category
    else:
        with pytest.raises(SessionExpired):
            fetch(working, session)


@pytest.mark.parametrize(
    "token",
    [
        rows([{"enelid": CUSTOMER}]),
        rows([{"access_token": TOKEN}]),
        rows([{"access_token": "", "enelid": CUSTOMER}]),
        rows([{"access_token": None, "enelid": CUSTOMER}]),
        rows([{"access_token": {"a": "b"}, "enelid": CUSTOMER}]),
        rows([]),
        {"message": "wrong password"},
    ],
    ids=["no token", "no customer", "empty", "nil", "nested", "no rows", "only a message"],
)
def test_a_sign_in_that_gives_no_session(token: Row) -> None:
    harness = answering(reply(token))
    assert refused(lambda: log_in(harness)) is ErrorCategory.INVALID_CREDENTIALS
    assert len(harness.requests) == 1


ODD_FAULT = envelope("<s:Fault>text<faultstring>no</faultstring></s:Fault>").encode()


@pytest.mark.parametrize(
    "response",
    [fault(200), fault(500), httpx.Response(500, content=ODD_FAULT)],
    ids=["200", "500", "unusual content"],
)
def test_a_fault(response: httpx.Response) -> None:
    harness = answering(response)
    # It may mean a refused password, which must not be sent again.
    assert refused(lambda: log_in(harness)) is ErrorCategory.ACTION_REQUIRED
    assert len(harness.requests) == 1
    _, working = start()
    session = log_in(working)
    working.handler = lambda request: response
    assert refused(lambda: fetch(working, session)) is ErrorCategory.PROVIDER_UNAVAILABLE


@pytest.mark.parametrize(
    ("response", "signing_in"),
    [
        (httpx.Response(500), ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.Response(500, text="  \n"), ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.Response(500, html=HTML), ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.Response(500, text="wrong password"), ErrorCategory.ACTION_REQUIRED),
        (httpx.Response(500, html="wrong password"), ErrorCategory.ACTION_REQUIRED),
        (httpx.Response(500, html="<b>wrong password</b>"), ErrorCategory.ACTION_REQUIRED),
        (httpx.Response(500, json={"error": "no"}), ErrorCategory.ACTION_REQUIRED),
        (reply(rows([]), 500), ErrorCategory.ACTION_REQUIRED),
    ],
    ids=["empty", "blank", "page", "text", "labelled text", "fragment", "json", "soap"],
)
def test_a_server_error_without_a_fault(
    response: httpx.Response, signing_in: ErrorCategory
) -> None:
    harness = answering(response)
    assert refused(lambda: log_in(harness)) is signing_in
    _, working = start()
    session = log_in(working)
    working.handler = lambda request: response
    assert refused(lambda: fetch(working, session)) is ErrorCategory.PROVIDER_UNAVAILABLE


def test_a_sign_in_answer_with_more_than_the_rows_cannot_be_read() -> None:
    answer = {"Rows": {"Row": {"access_token": TOKEN, "enelid": CUSTOMER}}, "message": "no"}
    assert refused(lambda: log_in(answering(reply(answer)))) is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize("status", [302, 307, 308])
def test_the_password_does_not_follow_a_redirect(status: int) -> None:
    moved = httpx.Response(status, headers={"location": "https://myppc.ppcenergy.ro/other"})
    harness = answering(moved)
    assert refused(lambda: log_in(harness)) is ErrorCategory.FORMAT_CHANGED
    assert len(harness.requests) == 1


# --- bills ---


def test_what_a_bill_says() -> None:
    snapshot = read()
    assert snapshot.complete
    first, second = snapshot.locations
    assert (first.provider_location_id, first.label, first.balance) == ("551", STREET, None)
    assert [len(first.bills), len(second.bills)] == [7, 5]
    bills = bills_of(snapshot)
    assert bills["7001"] == BillFacts(
        provider_bill_id="7001",
        number="PPCX1",
        issue_date=NOW.date().replace(month=1, day=10),
        due_date=NOW.date().replace(month=2, day=10),
        total=Money(123450, "RON"),
        remaining=Money(0, "RON"),
    )
    assert bills["7003"].remaining == Money(10005, "RON")
    assert bills["7003"].provider_status == "Neachitata"
    assert bills["7003"].total == Money(123450, "RON")
    assert bills["7003"].due_date == NOW.date().replace(month=2, day=10)


@pytest.mark.parametrize(
    ("issued", "settled"),
    [
        ("2026-03-11T23:59", True),
        ("2026-03-12T00:00", False),
        ("2026-03-15T00:00", False),
        ("2026-03-16T00:00", False),
        ("2027-01-01", False),
        ("", False),
        (None, False),
        ("10.01.2026", False),
        ("2026-02-30T00:00", False),
        ("20260110", False),
        ("2000-01-01T00:00", True),
        ("1999-12-31T00:00", False),
        ("0001-01-01T00:00", False),
    ],
)
def test_a_new_or_undated_bill_is_not_called_paid(issued: str | None, settled: bool) -> None:
    snapshot = read(lambda p: p.bills.update({"551": rows([bill(1, date=issued)])}))
    assert bills_of(snapshot)["7001"].remaining == (Money(0, "RON") if settled else None)


def test_a_bill_without_the_issue_date_element_is_not_called_paid() -> None:
    row = bill(1)
    del row["date"]
    snapshot = read(lambda p: p.bills.update({"551": rows([row])}))
    assert bills_of(snapshot)["7001"].remaining is None


@pytest.mark.parametrize(
    ("now", "settled"), [("2026-03-14T21:59", False), ("2026-03-14T22:00", True)]
)
def test_days_are_counted_in_romanian_time(now: str, settled: bool) -> None:
    """In winter it is the 15th in Romania from 22:00 UTC on the 14th."""
    connector, harness = start()
    connector.provider.bills["551"] = rows([bill(1, date="2026-03-11T00:00")])
    session = log_in(harness) | {"expires_at": "2026-04-01T00:00:00+00:00"}

    async def at(ctx: Context) -> Snapshot:
        ctx.now = lambda: datetime.fromisoformat(f"{now}+00:00")
        return await connector.fetch(ctx, session)

    remaining = bills_of(harness.run(at))["7001"].remaining
    assert remaining == (Money(0, "RON") if settled else None)


def test_an_unpaid_document_without_a_bill_becomes_one() -> None:
    snapshot = read(lambda p: p.list_unpaid(document(99), document(3)))
    assert snapshot.complete
    extra = bills_of(snapshot)["70099"]
    assert extra in snapshot.locations[0].bills
    assert extra == BillFacts(
        provider_bill_id="70099",
        number="DOC99",
        issue_date=None,
        due_date=NOW.date().replace(month=2, day=20),
        total=None,
        remaining=Money(10005, "RON"),
        provider_status="Neachitata",
    )


def test_it_goes_to_the_lowest_address_id_with_its_payment_code() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = rows(
            [group([address(3)]), group([address(1)], "111"), group([address(2)])]
        )
        provider.bills["553"] = rows([])
        provider.list_unpaid(document(99))

    third, first, second = read(change).locations
    assert [item.provider_bill_id for item in second.bills][-1] == "70099"
    assert "70099" not in [item.provider_bill_id for item in first.bills]
    # With an empty list and nothing unpaid, nothing is owed there.
    assert (third.bills, third.balance) == ((), Money(0, "RON"))


def test_a_document_of_no_address_makes_the_report_incomplete() -> None:
    def change(provider: Provider) -> None:
        provider.bills["552"] = rows([])
        provider.list_unpaid(document(99, paymentCode="424242"))

    snapshot = read(change)
    assert not snapshot.complete
    assert "70099" not in bills_of(snapshot)
    # It may be owed for this address, so that is not said to owe nothing.
    assert snapshot.locations[1].balance is None
    # Nor is any bill said to be paid: what is on the list may not be all of it.
    assert {item.remaining for item in bills_of(snapshot).values()} == {None}


@pytest.mark.parametrize("balance", ["0.00", "-5.00"])
def test_a_document_of_no_address_that_owes_nothing_changes_nothing(balance: str) -> None:
    def change(provider: Provider) -> None:
        provider.bills["552"] = rows([])
        provider.list_unpaid(document(99, paymentCode="424242", balance=balance))

    snapshot = read(change)
    assert snapshot.complete
    assert "70099" not in bills_of(snapshot)
    assert snapshot.locations[1].balance == Money(0, "RON")
    assert None not in {item.remaining for item in bills_of(snapshot).values()}


def test_an_address_with_only_an_unpaid_document_has_no_zero_balance() -> None:
    def change(provider: Provider) -> None:
        provider.bills = {"551": rows([]), "552": rows([])}
        provider.list_unpaid(document(99))

    first, second = read(change).locations
    assert (len(first.bills), first.balance) == (1, None)
    assert (second.bills, second.balance) == ((), Money(0, "RON"))


@pytest.mark.parametrize(
    "listed",
    [rows([]), rows([{"documentList": "", "clientCode": "1", "clientName": NAME}])],
)
def test_an_empty_list_means_nothing_unpaid(listed: Row) -> None:
    def change(provider: Provider) -> None:
        provider.unpaid = listed

    assert {item.remaining for item in bills_of(read(change)).values()} == {Money(0, "RON")}


@pytest.mark.parametrize(
    "listed",
    [
        {"message": "try later"},
        "",
        {"Rows": None},
        {"Rows": "text"},
        {"Rows": {"Other": "1"}},
        {"Rows": {"Row": {"documentList": ""}, "Other": "1"}},
        {"Rows": [{"Row": {"documentList": ""}}, {"Row": {"documentList": ""}}]},
        {"Rows": {"Row": ""}},
        {"Rows": "", "errorCode": "17"},
        {"Rows": {"Row": {"documentList": {"Row": document(3)}}}, "message": "partial"},
        rows([{"documentList": "", "message": "unavailable"}]),
        rows([{"documentList": "", "clientCode": "1", "errorCode": "17"}]),
        rows([{"clientName": NAME}]),
        rows([{"documentList": None}]),
        rows([{"documentList": {"Document": document(3)}}]),
    ],
)
def test_an_unpaid_list_that_cannot_be_read(listed: Any) -> None:
    def change(provider: Provider) -> None:
        provider.unpaid = listed

    format_changed(change)


def without(row: Row, name: str) -> Row:
    return {key: value for key, value in row.items() if key != name}


@pytest.mark.parametrize(
    "broken",
    [
        without(document(3), "documentId"),
        document(3, documentId=""),
        document(3, documentId=None),
        without(document(3), "balance"),
        document(3, balance=""),
        document(3, balance="100,05"),
        document(3, balance=None),
        document(3, balance="1e3"),
        without(document(3), "status"),
        without(document(3), "document"),
        without(document(3), "paymentCode"),
        without(document(3), "maturity"),
        document(3, maturity="soon"),
    ],
)
def test_a_document_that_cannot_be_read(broken: Row) -> None:
    format_changed(lambda p: p.list_unpaid(broken))


@pytest.mark.parametrize(
    "broken",
    [
        without(bill(1), "idInvoiceBill"),
        bill(1, idInvoiceBill=""),
        without(bill(1), "amount"),
        bill(1, amount=""),
        bill(1, amount=None),
        bill(1, amount="12.345"),
        bill(1, amount="RON 5"),
        without(bill(1), "bill"),
        without(bill(1), "maturity"),
        bill(1, maturity="31.01.2026"),
    ],
)
def test_a_bill_that_cannot_be_read(broken: Row) -> None:
    format_changed(lambda p: p.bills.update({"551": rows([broken])}))


def test_no_number_and_no_due_date_are_allowed_to_be_said() -> None:
    row = bill(1, bill="", maturity=None)
    found = bills_of(read(lambda p: p.bills.update({"551": rows([row])})))["7001"]
    assert (found.number, found.due_date) == (None, None)


@pytest.mark.parametrize(
    "listed",
    [{"message": "no"}, {"Rows": None}, "", {"Rows": "", "errorCode": "17"}],
)
def test_a_list_of_bills_or_addresses_without_rows(listed: Any) -> None:
    format_changed(lambda p: p.bills.update({"552": listed}))

    def change(provider: Provider) -> None:
        provider.addresses = listed

    format_changed(change)


@pytest.mark.parametrize(
    "groups",
    [
        [without(group([address(1)]), "paymentCode")],
        [group([address(1)], "")],
        [without(group([address(1)]), "consumptionLocations")],
        [group([without(address(1), "idConsumptionLocation")])],
        [group([without(address(1), "address")])],
        [group([address(1, address="")])],
    ],
)
def test_an_address_that_cannot_be_read(groups: list[Row]) -> None:
    def change(provider: Provider) -> None:
        provider.addresses = rows(groups)

    format_changed(change)


def test_no_address_at_all() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = rows([])
        provider.list_unpaid()

    snapshot = read(change)
    assert (snapshot.locations, snapshot.complete) == ((), True)


def test_an_address_listed_twice_is_read_once() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = rows([group([address(1)], "111"), group([address(1), address(2)])])
        provider.list_unpaid(document(99))

    first, second = read(change).locations
    # It has both payment codes.
    assert first.bills[-1].provider_bill_id == "70099"
    assert second.provider_location_id == "552"


def test_the_same_bill_or_document_twice_counts_once() -> None:
    def change(provider: Provider) -> None:
        provider.bills = {"551": rows([bill(1), bill(1)]), "552": rows([bill(1), bill(2)])}
        provider.list_unpaid(document(1), document(1), document(99), document(99))

    snapshot = read(change)
    first, second = snapshot.locations
    assert [item.provider_bill_id for item in first.bills] == ["7001", "70099"]
    assert [item.provider_bill_id for item in second.bills] == ["7002"]


def test_an_address_whose_bills_are_counted_elsewhere_owes_nothing_itself() -> None:
    def change(provider: Provider) -> None:
        provider.bills = {"551": rows([bill(1)]), "552": rows([bill(1)])}
        provider.list_unpaid()

    second = read(change).locations[1]
    assert (second.bills, second.balance) == ((), Money(0, "RON"))


@pytest.mark.parametrize(
    "other", [{"amount": "1.00"}, {"bill": "PPCX9"}, {"date": ""}, {"maturity": ""}]
)
def test_contradicting_bills(other: Row) -> None:
    format_changed(lambda p: p.bills.update({"552": rows([bill(1, **other)])}))


@pytest.mark.parametrize(
    "other",
    [{"balance": "1.00"}, {"status": "Alta"}, {"paymentCode": "1"}, {"maturity": ""}],
)
def test_contradicting_documents(other: Row) -> None:
    format_changed(lambda p: p.list_unpaid(document(3), document(3, **other)))


def test_nothing_private_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    connector, harness = start()
    fetch(harness, log_in(harness))
    connector.provider.bills["551"] = rows([bill(1, amount="x")])
    with pytest.raises(ConnectorError) as caught:
        fetch(harness, log_in(harness))
    logging.getLogger("bill_collector").error("check failed", exc_info=caught.value)
    written = caplog.text
    pair = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
    for secret in (NAME, STREET, PASSWORD, pair, TOKEN, CUSTOMER, "PPCX", "DOC3", "7001"):
        assert secret not in written


@pytest.mark.parametrize("amount", ["1000000000.00", "-1000000000.00"])
def test_the_largest_amounts_that_are_read(amount: str) -> None:
    snapshot = read(lambda p: p.list_unpaid(document(3, balance=amount)))
    minor = 100_000_000_000 if amount[0] != "-" else -100_000_000_000
    assert bills_of(snapshot)["7003"].remaining == Money(minor, "RON")


@pytest.mark.parametrize("amount", ["1000000000.01", "-1000000000.01", "9" * 19])
def test_an_amount_beyond_any_bill_is_not_read(amount: str) -> None:
    format_changed(lambda p: p.list_unpaid(document(3, balance=amount)))
    format_changed(lambda p: p.bills.update({"552": rows([bill(8, amount=amount)])}))
