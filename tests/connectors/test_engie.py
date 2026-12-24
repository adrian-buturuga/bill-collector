"""The Engie connector, against invented replies. Nothing here was sent by the provider."""

import io
import json
import logging
import traceback
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from importlib.metadata import version
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from contract import NOW, ConnectorContract, Harness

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
from bill_collector.connectors.engie import EngieConnector
from bill_collector.connectors.registry import REAL, Registry
from bill_collector.domain.bills import BillFacts
from bill_collector.domain.money import Money
from bill_collector.logs import configure_logging

USER = "owner@example.test"
PASSWORD = "Invented<&>Passw0rd"  # noqa: S105 - not a real one
TOKEN = "invented-token-0001"  # noqa: S105 - not a real one
STREET = "1 Invented Street, Faketown"
NAME = "Ion Inventatu"
PARTNER = "4400001"
BASE = "/myservices/v1/"
DETAILS = "invoices/ballance-details"

Row = dict[str, Any]


def address(number: int, **changes: Any) -> Row:
    """An address with the contract account 800<number>."""
    row = {
        "pa": PARTNER,
        "poc_number": f"550100{number}",
        "address": {
            "inline": f"{number} Invented Street, Faketown",
            "poc_number": f"550100{number}",
        },
        "cont_contract": [{"contract_account_number": 8000 + number}],
        "holder": True,
    }
    return row | changes


def invoice(number: int, **changes: Any) -> Row:
    row = {
        "invoice_number": 910000 + number,
        "invoiced_at": "2026-01-10",
        "due_date": "2026-02-10",
        "total": "1234.50",
        "unpaid": 0,
        "division": "gaz",
    }
    return row | changes


def answer(data: Any, **changes: Any) -> httpx.Response:
    body = {
        "error": False,
        "type": "success",
        "description": f"done for {NAME}",
        "data": data,
        "errors": [],
        "domain": "invented",
    }
    return httpx.Response(200, json=body | changes)


class Provider:
    """The provider's side; each attribute is what one request is answered with."""

    def __init__(self) -> None:
        self.login: Any = {"token": TOKEN, "refresh_token": "invented-refresh", "exp": "5400"}
        self.addresses = [address(1), address(2)]
        # The bills that each address lists, by the last digit of its number.
        self.history: dict[int, list[Row]] = {
            1: [
                invoice(1),
                invoice(2, unpaid="100.05"),
                invoice(3, division="elec"),
                invoice(3, division="elec"),
            ],
            2: [invoice(4), invoice(5)],
        }
        # What the balance details list, each with its contract account.
        self.open: list[tuple[int, Row]] = [(8001, invoice(2, unpaid="100.05"))]
        self.total: Any = None  # what the listed open amounts add up to
        self.pending: Any = []
        self.calls: list[str] = []

    def owe(self, *open_bills: tuple[int, Row]) -> None:
        self.open = list(open_bills)

    def details(self) -> Row:
        accounts = sorted({account for account, _ in self.open})
        total = self.total
        if total is None:
            total = f"{sum(float(row.get('unpaid', 0)) for _, row in self.open):.2f}"
        return {
            "total": total,
            "gaz": total,
            "invoices": [
                {
                    "contract_account": str(account),
                    "invoices": [
                        row | {"pa": PARTNER, "contract_account": str(account)}
                        for number, row in self.open
                        if number == account
                    ],
                }
                for account in accounts
            ],
            "pending": self.pending,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(BASE)
        self.calls.append(path)
        if path == "login":
            given = parse_qs(request.content.decode())
            if given != {"username": [USER], "password": [PASSWORD]}:
                return httpx.Response(200, json={"error": True, "description": f"no {NAME}"})
            return answer(self.login)
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        if path == "placesofconsumption":
            return answer({"places": self.addresses, "roles": [{"id": 1, "name": NAME}]})
        if path == DETAILS:
            return answer(self.details())
        number = int(path.removeprefix("invoices/history-only/550100"))
        bills = self.history.get(number, [])
        group = {"pa": PARTNER, "contract_account_number": 8000 + number, "invoices": bills}
        return answer([group])


class Served(EngieConnector):
    def __init__(self) -> None:
        self.provider = Provider()


class TestEngie(ConnectorContract):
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
        return httpx.Response(401, json={"error": True})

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


def placed(snapshot: Snapshot) -> list[list[str]]:
    return [[item.provider_bill_id for item in place.bills] for place in snapshot.locations]


def balances(snapshot: Snapshot) -> list[Money | None]:
    return [place.balance for place in snapshot.locations]


def ron(minor: int) -> Money:
    return Money(minor, "RON")


def refused(action: Callable[[], object]) -> ErrorCategory:
    with pytest.raises(ConnectorError) as caught:
        action()
    text = "".join(traceback.format_exception(caught.value))
    for secret in (USER, PASSWORD, TOKEN, NAME, STREET, "91000", "550100", "gwss.engie"):
        assert secret not in str(caught.value)
    for secret in (NAME, STREET, PASSWORD, TOKEN, "91000", "550100"):
        assert secret not in text
    return caught.value.category


def format_changed(change: Callable[[Provider], object]) -> None:
    assert refused(lambda: read(change)) is ErrorCategory.FORMAT_CHANGED


def without(row: Row, name: str) -> Row:
    return {key: value for key, value in row.items() if key != name}


# --- the manifest and the requests ---


def test_manifest_and_registry() -> None:
    manifest = EngieConnector.manifest
    assert (manifest.id, manifest.name) == ("engie", "Engie Romania")
    assert manifest.hosts == {"gwss.engie.ro"}
    assert [(item.name, item.label_key, item.secret) for item in manifest.fields] == [
        ("username", "connector.engie.username", False),
        ("password", "connector.engie.password", True),
    ]
    assert not manifest.interactive_login and manifest.keep_alive is None
    assert manifest.unique_bill_ids
    assert REAL["engie"] is EngieConnector
    assert Registry(enable_simulated=False, providers=["engie"]).offers("engie")


def test_requests_are_those_of_the_app() -> None:
    _, harness = start()
    fetch(harness, log_in(harness))
    base = "https://gwss.engie.ro/myservices/v1/"
    history = "?startDate=2025-03-15&endDate=2026-03-15&pa=4400001"
    assert [(item.method, str(item.url)) for item in harness.requests] == [
        ("POST", f"{base}login"),
        ("GET", f"{base}placesofconsumption"),
        ("GET", f"{base}invoices/history-only/5501001{history}"),
        ("GET", f"{base}invoices/history-only/5501002{history}"),
        ("POST", f"{base}invoices/ballance-details"),
    ]
    for request in harness.requests:
        assert request.headers["device-id"] == "bill-collector"
        agent = f"BillCollector/{version('bill-collector')} MyENGIE/2.1.11"
        assert request.headers["user-agent"] == agent
        assert request.headers["app-version"] == "2.1.11"
        assert request.headers["source"] == "android"
    first, *others = harness.requests
    assert "authorization" not in first.headers
    assert first.headers["content-type"] == "application/x-www-form-urlencoded"
    assert all(item.headers["authorization"] == f"Bearer {TOKEN}" for item in others)
    assert all(b"Passw0rd" not in item.content for item in others)
    assert json.loads(others[-1].content) == {"contract_account": ["8001", "8002"]}


def test_the_history_ends_today_in_romania() -> None:
    connector, harness = start()
    session = log_in(harness) | {"expires_at": "2026-04-01T00:00:00+00:00"}

    async def at(ctx: Context) -> Snapshot:
        ctx.now = lambda: datetime.fromisoformat("2026-03-14T22:00:00+00:00")
        return await connector.fetch(ctx, session)

    harness.run(at)
    params = harness.requests[2].url.params
    assert (params["startDate"], params["endDate"]) == ("2025-03-15", "2026-03-15")


# --- sessions ---


def test_a_session_lasts_90_minutes() -> None:
    _, harness = start()
    assert log_in(harness) == {
        "token": TOKEN,
        "expires_at": (NOW + timedelta(minutes=90)).isoformat(),
    }


@pytest.mark.parametrize(
    "session",
    [
        {"token": TOKEN, "expires_at": NOW.isoformat()},
        {"token": TOKEN, "expires_at": "2026-03-15T11:59:00Z"},
        {"token": TOKEN, "expires_at": "2026-03-16T00:00:00"},
        {"token": TOKEN, "expires_at": "later"},
        {"token": TOKEN},
        {"expires_at": "2026-03-16T00:00:00+00:00"},
    ],
    ids=["now", "past", "no zone", "unreadable", "no time", "no token"],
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
    challenge = Challenge("code", "connector.engie.password")

    def reply() -> None:
        harness.run(lambda ctx: harness.connector.answer(ctx, challenge, "1"))

    assert refused(reply) is ErrorCategory.FORMAT_CHANGED
    assert not harness.requests


def answering(response: httpx.Response) -> Harness:
    return Harness(EngieConnector(), lambda request: response)


HTML = "<!DOCTYPE html><html><body>Access denied</body></html>"


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("body", "category"),
    [
        ({}, ErrorCategory.INVALID_CREDENTIALS),
        ({"text": "denied"}, ErrorCategory.INVALID_CREDENTIALS),
        ({"json": {"error": True}}, ErrorCategory.INVALID_CREDENTIALS),
        ({"html": HTML}, ErrorCategory.BLOCKED),
    ],
    ids=["empty", "text", "json", "page"],
)
def test_a_refusal(status: int, body: dict[str, Any], category: ErrorCategory) -> None:
    harness = answering(httpx.Response(status, **body))
    assert refused(lambda: log_in(harness)) is category
    assert len(harness.requests) == 1
    _, working = start()
    session = log_in(working)
    working.handler = lambda request: httpx.Response(status, **body)
    if category is ErrorCategory.BLOCKED:
        assert refused(lambda: fetch(working, session)) is category
    else:
        with pytest.raises(SessionExpired):
            fetch(working, session)


def test_an_answer_that_says_error() -> None:
    response = httpx.Response(200, json={"error": True, "description": f"no {NAME}", "data": []})
    harness = answering(response)
    assert refused(lambda: log_in(harness)) is ErrorCategory.INVALID_CREDENTIALS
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
        (httpx.Response(500, json={"error": True}), ErrorCategory.ACTION_REQUIRED),
    ],
    ids=["empty", "blank", "page", "text", "labelled text", "json"],
)
def test_a_server_error(response: httpx.Response, signing_in: ErrorCategory) -> None:
    harness = answering(response)
    assert refused(lambda: log_in(harness)) is signing_in
    assert len(harness.requests) == 1
    _, working = start()
    session = log_in(working)
    working.handler = lambda request: response
    assert refused(lambda: fetch(working, session)) is ErrorCategory.PROVIDER_UNAVAILABLE


@pytest.mark.parametrize(
    "data",
    [None, [], {}, {"token": ""}, {"token": None}, {"token": 5}, {"message": "wrong password"}],
)
def test_a_sign_in_that_gives_no_session(data: Any) -> None:
    harness = answering(answer(data))
    assert refused(lambda: log_in(harness)) is ErrorCategory.INVALID_CREDENTIALS
    assert len(harness.requests) == 1


@pytest.mark.parametrize("error", [None, "false", 0])
def test_a_sign_in_answer_that_cannot_be_read(error: Any) -> None:
    harness = answering(answer({"token": TOKEN}, error=error))
    assert refused(lambda: log_in(harness)) is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize("status", [302, 307, 308])
def test_the_password_does_not_follow_a_redirect(status: int) -> None:
    moved = httpx.Response(status, headers={"location": "https://gwss.engie.ro/other"})
    harness = answering(moved)
    assert refused(lambda: log_in(harness)) is ErrorCategory.FORMAT_CHANGED
    assert len(harness.requests) == 1


# --- addresses and bills ---


def test_what_a_bill_says() -> None:
    snapshot = read()
    assert snapshot.complete
    first, second = snapshot.locations
    assert (first.provider_location_id, first.label) == ("5501001", STREET)
    # Gas and electricity list one bill twice; it counts once.
    assert placed(snapshot) == [["910001", "910002", "910003"], ["910004", "910005"]]
    # Something is unpaid at the first; every bill of the second is settled.
    assert (first.balance, second.balance) == (None, ron(0))
    assert bills_of(snapshot)["910002"] == BillFacts(
        provider_bill_id="910002",
        number="910002",
        issue_date=NOW.date().replace(month=1, day=10),
        due_date=NOW.date().replace(month=2, day=10),
        total=ron(123450),
        remaining=ron(10005),
    )
    assert bills_of(snapshot)["910001"].remaining == ron(0)


@pytest.mark.parametrize(
    ("given", "minor"),
    [
        (12, 1200),
        ("12.5", 1250),
        ("0.00", 0),
        (0, 0),
        ("-3.10", -310),
        (12.5, 1250),
        (100.05, 10005),
        (-3.1, -310),
        (0.0, 0),
    ],
)
def test_amounts(given: Any, minor: int) -> None:
    def change(provider: Provider) -> None:
        provider.history[2] = [invoice(4, unpaid=given, total=given)]

    bill = bills_of(read(change))["910004"]
    assert (bill.total, bill.remaining) == (ron(minor), ron(minor))


def test_a_bill_without_an_unpaid_amount_is_unknown() -> None:
    snapshot = read(lambda p: p.history.update({2: [without(invoice(4), "unpaid")]}))
    assert bills_of(snapshot)["910004"].remaining is None


def test_dates_may_say_nothing() -> None:
    row = invoice(4, invoiced_at=None, due_date="")
    bill = bills_of(read(lambda p: p.history.update({2: [row]})))["910004"]
    assert (bill.issue_date, bill.due_date) == (None, None)


BROKEN = [
    without(invoice(4), "invoice_number"),
    invoice(4, invoice_number=None),
    invoice(4, invoice_number=""),
    invoice(4, invoice_number="A1"),
    invoice(4, invoice_number=True),
    without(invoice(4), "total"),
    invoice(4, total=None),
    invoice(4, total="12,50"),
    invoice(4, total=12.505),
    invoice(4, total=0.001),
    invoice(4, total=True),
    invoice(4, unpaid=None),
    invoice(4, unpaid=""),
    invoice(4, unpaid=12.505),
    invoice(4, unpaid="soon"),
    without(invoice(4), "due_date"),
    invoice(4, due_date="10.02.2026"),
    invoice(4, due_date="2026-02-30"),
    without(invoice(4), "invoiced_at"),
    invoice(4, invoiced_at="20260110"),
    "910004",
]


@pytest.mark.parametrize("broken", BROKEN)
def test_a_bill_that_cannot_be_read(broken: Any) -> None:
    format_changed(lambda p: p.history.update({2: [broken]}))


@pytest.mark.parametrize("broken", BROKEN[:-1])
def test_an_unpaid_bill_that_cannot_be_read(broken: Row) -> None:
    def change(provider: Provider) -> None:
        provider.owe((8001, broken))
        provider.total = "1.00"

    format_changed(change)


@pytest.mark.parametrize(
    "other",
    [
        {"total": "1.00"},
        {"unpaid": "1.00"},
        {"due_date": "2026-02-11"},
        {"invoiced_at": "2026-01-11"},
    ],
)
def test_contradicting_entries(other: Row) -> None:
    format_changed(lambda p: p.history.update({2: [invoice(4), invoice(4, **other)]}))
    format_changed(lambda p: p.history.update({2: [invoice(1, **other)]}))
    format_changed(lambda p: p.owe((8001, invoice(1, **other))))


@pytest.mark.parametrize("unknown_first", [True, False])
def test_what_one_entry_leaves_out_another_may_say(unknown_first: bool) -> None:
    listed = without(invoice(2), "unpaid")

    def change(provider: Provider) -> None:
        if unknown_first:
            provider.history[1] = [listed]
        else:
            provider.history[1] = [invoice(2, unpaid="100.05")]
            provider.owe((8001, listed))
            provider.total = "100.05"

    assert bills_of(read(change))["910002"].remaining == ron(10005)


def test_a_bill_at_two_addresses_goes_to_the_lowest_number() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = [address(2), address(1)]
        provider.history = {1: [invoice(1)], 2: [invoice(1)]}
        provider.owe()

    snapshot = read(change)
    assert [item.provider_location_id for item in snapshot.locations] == ["5501002", "5501001"]
    assert placed(snapshot) == [[], ["910001"]]
    # What one listed is counted at the other, and nothing is unpaid at either.
    assert balances(snapshot) == [ron(0), ron(0)]


def test_an_old_unpaid_bill_comes_from_the_balance_details() -> None:
    old = invoice(99, invoiced_at="2024-01-10", due_date="2024-02-10", unpaid="50.00")
    snapshot = read(lambda p: p.owe((8002, old), (8001, invoice(2, unpaid="100.05"))))
    assert snapshot.complete
    extra = bills_of(snapshot)["910099"]
    assert extra in snapshot.locations[1].bills
    assert extra.remaining == ron(5000)


def test_an_account_of_two_addresses_gives_the_bill_to_the_lowest() -> None:
    def change(provider: Provider) -> None:
        shared = [{"contract_account_number": 8001}]
        provider.addresses = [address(2, cont_contract=shared), address(1)]
        provider.history = {}
        provider.owe((8001, invoice(99, unpaid="5.00")))

    assert placed(read(change)) == [[], ["910099"]]


def test_the_history_also_says_which_account_an_address_has() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = [address(1, cont_contract=[]), address(2)]
        provider.owe((8001, invoice(99, unpaid="5.00")))
        provider.history = {}

    snapshot = read(change)
    assert snapshot.complete
    assert placed(snapshot) == [["910099"], []]


@pytest.mark.parametrize("unpaid", ["5.00", None])
def test_an_unpaid_bill_of_no_address(unpaid: str | None) -> None:
    row = invoice(99, unpaid=unpaid) if unpaid else without(invoice(99), "unpaid")

    def change(provider: Provider) -> None:
        provider.history[2] = []
        provider.owe((8001, invoice(2, unpaid="100.05")), (9999, row))

    snapshot = read(change)
    assert not snapshot.complete
    assert "910099" not in bills_of(snapshot)
    # What Engie says of each other bill stays, but no address is said to owe nothing.
    assert {item.remaining for item in bills_of(snapshot).values()} == {ron(0), ron(10005)}
    assert balances(snapshot) == [None, None]


def test_a_paid_bill_of_no_address_changes_nothing() -> None:
    snapshot = read(lambda p: p.owe((8001, invoice(2, unpaid="100.05")), (9999, invoice(99))))
    assert snapshot.complete and "910099" not in bills_of(snapshot)


# --- balances ---


def one(provider: Provider) -> None:
    provider.addresses = [address(1)]


@pytest.mark.parametrize(
    ("total", "balance"), [("100.05", 10005), ("999.00", 99900), ("0.00", 0), (-5, -500)]
)
def test_one_address_has_the_total_as_its_balance(total: Any, balance: int) -> None:
    def change(provider: Provider) -> None:
        one(provider)
        provider.total = total

    snapshot = read(change)
    assert snapshot.complete
    assert balances(snapshot) == [ron(balance)]
    assert bills_of(snapshot)["910002"].remaining == ron(10005)


def test_an_address_without_bills_owes_nothing_if_the_total_is_explained() -> None:
    snapshot = read(lambda p: p.history.update({2: []}))
    assert snapshot.complete
    assert balances(snapshot) == [None, ron(0)]


@pytest.mark.parametrize("total", ["100.06", "999.00"])
def test_a_total_higher_than_the_bills_name(total: str) -> None:
    def change(provider: Provider) -> None:
        provider.history[2] = []
        provider.total = total

    snapshot = read(change)
    assert not snapshot.complete
    assert balances(snapshot) == [None, None]
    assert bills_of(snapshot)["910002"].remaining == ron(10005)


@pytest.mark.parametrize("total", ["100.05", "100.00", "0.00", "-50.00"])
def test_a_total_that_hides_no_debt(total: str) -> None:
    def change(provider: Provider) -> None:
        provider.history[2] = []
        provider.total = total

    snapshot = read(change)
    assert snapshot.complete
    assert balances(snapshot) == [None, ron(0)]


def test_credits_do_not_count_among_the_amounts_named() -> None:
    def change(provider: Provider) -> None:
        provider.history = {1: [invoice(1, unpaid="100.00"), invoice(2, unpaid="-50.00")], 2: []}
        provider.owe()
        provider.total = "100.01"

    assert not read(change).complete


@pytest.mark.parametrize("padded", ["0910001", "000910001"])
def test_a_bill_number_is_the_same_with_leading_zeros(padded: str) -> None:
    def change(provider: Provider) -> None:
        provider.history = {1: [invoice(1, invoice_number=padded)], 2: [invoice(1)]}
        provider.owe()

    snapshot = read(change)
    assert placed(snapshot) == [["910001"], []]


def test_a_key_named_twice_is_not_read() -> None:
    body = (
        '{"error": false, "errors": [], "data": '
        '{"total": "100.00", "total": "0.00", "invoices": [], "pending": []}}'
    )
    response = httpx.Response(200, content=body, headers={"content-type": "application/json"})
    assert replacing(DETAILS, response)() is ErrorCategory.FORMAT_CHANGED


def test_an_unknown_amount_allows_no_balance_of_zero() -> None:
    def change(provider: Provider) -> None:
        provider.history = {1: [without(invoice(1), "unpaid")], 2: []}
        provider.owe()

    snapshot = read(change)
    assert snapshot.complete
    assert balances(snapshot) == [None, None]


@pytest.mark.parametrize(("total", "given"), [("100.05", [10005]), ("0.00", [None])])
def test_something_pending(total: str, given: list[int | None]) -> None:
    def change(provider: Provider) -> None:
        one(provider)
        provider.pending = [{"anything": NAME}]
        provider.total = total

    snapshot = read(change)
    assert not snapshot.complete
    assert balances(snapshot) == [None if item is None else ron(item) for item in given]
    assert bills_of(snapshot)["910001"].remaining == ron(0)


def test_something_pending_gives_no_address_a_zero() -> None:
    def change(provider: Provider) -> None:
        provider.history[2] = []
        provider.pending = [1]

    assert balances(read(change)) == [None, None]


# --- answers that cannot be read ---


def replacing(path: str, response: httpx.Response) -> Callable[[], ErrorCategory]:
    """What a fetch ends with if the request to a path gets this answer."""
    connector, harness = start()
    session = log_in(harness)
    harness.handler = lambda request: (
        response if path in request.url.path else connector.provider.handle(request)
    )
    return lambda: refused(lambda: fetch(harness, session))


EMPTY = {"total": "0.00", "invoices": [], "pending": []}
PATHS = [
    ("placesofconsumption", {"places": []}),
    ("history-only/5501002", []),
    (DETAILS, EMPTY),
]


@pytest.mark.parametrize(("path", "empty"), PATHS)
@pytest.mark.parametrize(
    "beside",
    [{"message": "unavailable"}, {"errors": ["unavailable"]}, {"errorCode": 17}],
    ids=["message", "errors", "code"],
)
def test_a_message_beside_empty_data(path: str, empty: Any, beside: Row) -> None:
    assert replacing(path, answer(empty, **beside))() is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("placesofconsumption", None),
        ("placesofconsumption", {"places": []}),
        ("placesofconsumption", {"places": [], "roles": [{"id": 1}]}),
        ("history-only/5501002", None),
        ("history-only/5501002", {}),
        ("history-only/5501002", [{"contract_account_number": 8002}]),
        ("history-only/5501002", [{"contract_account_number": 8002, "invoices": None}]),
        ("history-only/5501002", [{"invoices": []}]),
        ("history-only/5501002", ["text"]),
        (DETAILS, None),
        (DETAILS, []),
        (DETAILS, without(EMPTY, "total")),
        (DETAILS, without(EMPTY, "invoices")),
        (DETAILS, without(EMPTY, "pending")),
        (DETAILS, EMPTY | {"total": None}),
        (DETAILS, EMPTY | {"pending": None}),
        (DETAILS, EMPTY | {"invoices": {}}),
        (DETAILS, EMPTY | {"invoices": [{"contract_account": "8001"}]}),
        (DETAILS, EMPTY | {"invoices": [{"invoices": [invoice(9, unpaid=1)]}]}),
    ],
)
def test_data_that_cannot_be_read(path: str, data: Any) -> None:
    assert replacing(path, answer(data))() is ErrorCategory.FORMAT_CHANGED


def test_an_answer_without_data() -> None:
    body = {"error": False, "errors": []}
    assert replacing(DETAILS, httpx.Response(200, json=body))() is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    "broken",
    [
        without(address(1), "pa"),
        without(address(1), "poc_number"),
        without(address(1), "address"),
        without(address(1), "cont_contract"),
        address(1, poc_number="../login"),
        address(1, pa=""),
        address(1, address={}),
        address(1, address={"inline": ""}),
        address(1, address="text"),
        address(1, cont_contract=None),
        address(1, cont_contract=[{}]),
    ],
)
def test_an_address_that_cannot_be_read(broken: Row) -> None:
    def change(provider: Provider) -> None:
        provider.addresses = [broken, address(2)]

    format_changed(change)


def test_no_contract_account_at_all() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = []

    format_changed(change)
    connector, harness = start()
    connector.provider.addresses = [address(1, cont_contract=[])]
    session = log_in(harness)
    harness.handler = lambda request: (
        answer([]) if "history" in request.url.path else connector.provider.handle(request)
    )
    assert refused(lambda: fetch(harness, session)) is ErrorCategory.FORMAT_CHANGED


def test_an_address_listed_twice_is_read_once() -> None:
    def change(provider: Provider) -> None:
        provider.addresses = [address(1), address(1), address(2)]

    snapshot = read(change)
    assert [item.provider_location_id for item in snapshot.locations] == ["5501001", "5501002"]


@pytest.fixture
def written() -> Iterator[io.StringIO]:
    """What the application writes, set up as it is when it runs, at its most talkative.

    The path of a history request holds values, and only this setup keeps httpx from it.
    """
    names = ("", "uvicorn", "uvicorn.error", "httpx", "httpcore", "sqlalchemy", "asyncio")
    loggers = [logging.getLogger(name) for name in (*names, "uvicorn.access", "alembic")]
    saved = [(item, item.level, list(item.handlers), item.propagate) for item in loggers]
    stream = io.StringIO()
    configure_logging(logging.DEBUG, stream)
    yield stream
    for logger, level, handlers, propagate in saved:
        logger.setLevel(level)
        logger.handlers = handlers
        logger.propagate = propagate


def test_nothing_private_is_logged(written: io.StringIO) -> None:
    connector, harness = start()
    fetch(harness, log_in(harness))
    connector.provider.history[1] = [invoice(1, total="x")]
    with pytest.raises(ConnectorError) as caught:
        fetch(harness, log_in(harness))
    logging.getLogger("bill_collector").error("check failed", exc_info=caught.value)
    assert "check failed" in written.getvalue()
    text = written.getvalue() + "".join(traceback.format_exception(caught.value))
    for secret in (NAME, STREET, PASSWORD, "Passw0rd", TOKEN, "91000", "550100", "4400001"):
        assert secret not in text


@pytest.mark.parametrize("amount", [1_000_000_000, "-1000000000.00", 1000000000.0])
def test_the_largest_amounts_that_are_read(amount: Any) -> None:
    row = invoice(4, unpaid=amount, total=amount)
    bill = bills_of(read(lambda p: p.history.update({2: [row]})))["910004"]
    assert bill.total is not None and abs(bill.total.minor) == 100_000_000_000


@pytest.mark.parametrize("amount", ["1000000000.01", -1_000_000_001, 1000000000.01, 10**30, 1e300])
def test_an_amount_beyond_any_bill_is_not_read(amount: Any) -> None:
    format_changed(lambda p: p.history.update({2: [invoice(4, total=amount)]}))
    format_changed(lambda p: p.history.update({2: [invoice(4, unpaid=amount)]}))

    def change(provider: Provider) -> None:
        one(provider)
        provider.total = amount

    format_changed(change)
