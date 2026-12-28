"""The Vodafone connector, against invented replies. Nothing here was sent by the provider."""

import json
import logging
import time
import traceback
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import product
from typing import Any

import httpx
import pytest
from contract import NOW, ConnectorContract, Harness
from hypothesis import example, given, settings
from hypothesis import strategies as st

from bill_collector.connectors import vodafone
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
from bill_collector.connectors.registry import REAL, Registry
from bill_collector.connectors.vodafone import VodafoneConnector
from bill_collector.domain.bills import BillFacts, location_breakdown
from bill_collector.domain.money import Money
from bill_collector.logs import configure_logging
from bill_collector.web.signin import DETAILS
from bill_collector.web.translations import load_texts

ACCOUNT = "700111222"
OTHER = "700333444"
THIRD = "700555666"
PASTED = {"accessToken": "pasted-access-qz", "refreshToken": "pasted-refresh-qz"}
TEXT = json.dumps(PASTED)

REFRESH = "POST /dxl-aws-sso/refresh/shopcbuweb"
USERINFO = "GET /dxl-shop-cbu-customer/userinfo"
ROLES = "GET /dxl-identity-selector/contact-roles"
BILLS = "GET /dxl-ebill/api/customerBill"

type Row = dict[str, Any]


def money(value: object, unit: str = "lei") -> Row:
    return {"value": value, "unit": unit}


def bill(number: str, issued: str, total: float, **changes: Any) -> Row:
    return {
        "id": number,
        "billNo": f"VDF-{number}",
        "billDate": f"{issued}T00:00:00+02:00",
        "paymentDueDate": "2026-03-28T00:00:00+02:00",
        "amountDue": money(total),
        "paymentStatus": "PARTIALLY_PAID",
    } | changes


def role(number: object, entity_class: str = "BAN") -> Row:
    return {"entityClass": entity_class, "entityId": "990000001", "ban": {"crmBanFaId": number}}


class Site:
    """Vodafone's side; refresh tokens work once."""

    def __init__(self) -> None:
        self.bills: list[Row] = [
            bill("11", "2026-01-05", 40.5),
            bill("13", "2026-03-05", 60.25),
            bill("12", "2026-02-05", 50),
        ]
        self.balance: Any = 60.25
        self.roles: Any = [role(ACCOUNT), role(int(OTHER)), role("1", "Customer")]
        self.selected: list[Any] = []  # what each next userinfo names, then ``account``
        self.account = ACCOUNT
        self.answers: dict[str, httpx.Response] = {}
        self.calls: list[str] = []
        self.issued = 0
        self.refresh = {PASTED["refreshToken"]}
        self.access = ""

    def listed(self) -> list[Row]:
        """The bills, each with the account's balance and what Vodafone calls left to pay."""
        found = []
        for row in self.bills:
            due = row.get("amountDue")
            total = due["value"] if isinstance(due, dict) else None
            extra: Row = {
                "financialAccount": {
                    "id": "1",
                    "accountBalance": [{"amount": money(self.balance)}],
                }
            }
            if isinstance(self.balance, int | float) and isinstance(total, int | float):
                extra["leftToPay"] = money(min(total, self.balance))
            found.append(extra | row)
        return found

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert (request.url.scheme, request.url.host) == ("https", "authprime.vodafone.ro")
        call = f"{request.method} {request.url.path}"
        self.calls.append(call)
        if call in self.answers:
            return self.answers[call]
        if call == REFRESH:
            sent = json.loads(request.content)
            if sent["refreshToken"] not in self.refresh:
                return httpx.Response(401, json={"message": "invented"})
            self.refresh.remove(sent["refreshToken"])
            self.issued += 1
            self.access = f"access-{self.issued}-qz"
            self.refresh.add(f"refresh-{self.issued}-qz")
            pair = {"accessToken": self.access, "refreshToken": f"refresh-{self.issued}-qz"}
            return httpx.Response(200, json=pair)
        if request.headers["authorization"] != f"Bearer {self.access}":
            return httpx.Response(401, json={"message": "invented"})
        if call == USERINFO:
            selected = self.selected.pop(0) if self.selected else self.account
            return httpx.Response(200, json={"vfOdsBan": selected, "name": "Invented"})
        if call == ROLES:
            return httpx.Response(200, json=self.roles)
        assert call == BILLS and request.url.params["banId"] == self.account
        return httpx.Response(200, json=self.listed())


def start(site: Site | None = None) -> tuple[Site, Harness]:
    site = site or Site()
    return site, Harness(VodafoneConnector(), site.handle)


async def paste(connector: Connector, ctx: Context, text: str) -> Session:
    question = await connector.login(ctx, {})
    assert isinstance(question, Challenge) and question.kind == "paste"
    result = await connector.answer(ctx, question, text)
    assert not isinstance(result, Challenge)
    return result


def log_in(harness: Harness, text: str = TEXT) -> Session:
    return harness.run(lambda ctx: paste(harness.connector, ctx, text))


def fetch(harness: Harness, session: Session, now: datetime = NOW) -> Snapshot:
    async def at(ctx: Context) -> Snapshot:
        ctx.now = lambda: now
        return await harness.connector.fetch(ctx, session)

    return harness.run(at)


def refresh(harness: Harness, session: Session) -> Session:
    return harness.run(lambda ctx: harness.connector.refresh(ctx, session))


def read(change: Callable[[Site], None] = lambda site: None, now: datetime = NOW) -> Snapshot:
    site, harness = start()
    session = log_in(harness)
    change(site)
    return fetch(harness, session, now)


def holding(bills: list[Row], balance: object) -> Callable[[Site], None]:
    def change(site: Site) -> None:
        site.bills, site.balance = bills, balance

    return change


def facts(snapshot: Snapshot) -> dict[str, BillFacts]:
    [location] = snapshot.locations
    return {item.provider_bill_id: item for item in location.bills}


def remaining(snapshot: Snapshot) -> dict[str, int | None]:
    return {
        key: None if item.remaining is None else item.remaining.minor
        for key, item in facts(snapshot).items()
    }


def failure(action: Callable[[], object]) -> ConnectorError:
    with pytest.raises(ConnectorError) as caught:
        action()
    return caught.value


# --- the manifest and the requests ---


def test_manifest_and_registry() -> None:
    manifest = VodafoneConnector.manifest
    assert (manifest.id, manifest.name) == ("vodafone", "Vodafone")
    assert manifest.hosts == {"authprime.vodafone.ro"}
    assert manifest.fields == () and manifest.interactive_login
    assert manifest.keep_alive == timedelta(minutes=30) and manifest.unique_bill_ids
    assert manifest.unique_locations
    assert REAL["vodafone"] is VodafoneConnector
    assert Registry(enable_simulated=False, providers=["vodafone"]).offers("vodafone")


@pytest.mark.parametrize("language", ["en", "ro"])
def test_the_page_tells_the_owner_what_to_do(language: str) -> None:
    texts = load_texts(language)
    key = VodafoneConnector.manifest.instructions_key
    assert key
    steps = texts[key].format().split("\n")
    command = (
        "`copy(JSON.stringify(JSON.parse(JSON.parse(localStorage['persist:root']).auth).baseSSO))`"
    )
    assert len(steps) == 6 and command in steps[2] and "undefined" in steps[2]
    assert all(name in steps[0] for name in ("vodafone.ro", "Chrome", "Edge"))
    # Paste first: closing a private window may clear the clipboard. Then close, then send.
    paste, close, send = {
        "en": ("Paste", "Close the private window without signing out", "send the text"),
        "ro": ("Lipiți", "Închideți fereastra privată fără să vă deconectați", "trimiteți textul"),
    }[language]
    assert steps[3].startswith(paste)
    assert steps[4].startswith(close) and send in steps[4]
    # What stays in the clipboard and its history is as good as signed in.
    assert "Win+V" in steps[5]


def test_requests_are_those_of_the_website() -> None:
    _, harness = start()
    session = log_in(harness)
    refresh_ = harness.requests[0]
    assert json.loads(refresh_.content) == PASTED
    assert "authorization" not in refresh_.headers
    fetch(harness, session)
    base = "https://authprime.vodafone.ro"
    userinfo = ("GET", f"{base}/dxl-shop-cbu-customer/userinfo")
    assert [(item.method, str(item.url)) for item in harness.requests] == [
        ("POST", f"{base}/dxl-aws-sso/refresh/shopcbuweb"),
        userinfo,
        userinfo,
        ("GET", f"{base}/dxl-identity-selector/contact-roles?skipCache=true"),
        ("GET", f"{base}/dxl-ebill/api/customerBill?banId={ACCOUNT}"),
        userinfo,
    ]
    for request in harness.requests:
        assert request.headers["origin"] == "https://www.vodafone.ro"
        assert request.headers["referer"] == "https://www.vodafone.ro/"
        assert request.headers["user-agent"] == "BillCollector/1.0"
    assert all(
        item.headers["authorization"] == "Bearer access-1-qz" for item in harness.requests[1:]
    )


# --- signing in ---


@pytest.mark.parametrize(
    "text",
    [TEXT, json.dumps({"baseSSO": PASTED, "extendedSSO": {}}), json.dumps(PASTED, indent=2)],
)
def test_the_copied_text_signs_in(text: str) -> None:
    _, harness = start()
    assert log_in(harness, text) == {
        "access": "access-1-qz",
        "refresh": "refresh-1-qz",
        "account": ACCOUNT,
    }
    [(made, saved)] = harness.saved
    assert made == 1 and saved == {"access": "access-1-qz", "refresh": "refresh-1-qz"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "undefined",
        "secret words",
        "[1]",
        '"text"',
        json.dumps({"accessToken": "secret"}),
        json.dumps({"accessToken": "secret", "refreshToken": ""}),
        json.dumps({"accessToken": "secret", "refreshToken": 5}),
        json.dumps({"accessToken": "secret words", "refreshToken": "r"}),
        json.dumps({"accessToken": "sécret", "refreshToken": "r"}),
        json.dumps({"baseSSO": "secret"}),
        "[" * 15000,
    ],
)
def test_other_text_is_refused_without_a_request(text: str) -> None:
    _, harness = start()
    error = failure(lambda: log_in(harness, text))
    assert (error.category, error.detail_key) == (
        ErrorCategory.INVALID_CREDENTIALS,
        "not_the_text",
    )
    assert harness.requests == []
    assert "secret" not in str(error) + repr(error.args)


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_copy_names_the_likely_reasons(status: int) -> None:
    site, harness = start()
    site.answers[REFRESH] = httpx.Response(status, json={"message": "invented"})
    error = failure(lambda: log_in(harness))
    assert (error.category, error.detail_key) == (
        ErrorCategory.INVALID_CREDENTIALS,
        "tokens_refused",
    )
    text = load_texts("en")[DETAILS[error.detail_key]]
    assert "signed in" in text and "computer" in text


@pytest.mark.parametrize("answer", [{"name": "x"}, {"vfOdsBan": ""}, {"vfOdsBan": "12a"}, []])
def test_a_sign_in_without_a_billing_account(answer: Any) -> None:
    site, harness = start()
    site.answers[USERINFO] = httpx.Response(200, json=answer)
    error = failure(lambda: log_in(harness))
    assert (error.category, error.detail_key) == (ErrorCategory.FORMAT_CHANGED, "copy_used")


@pytest.mark.parametrize(
    "answer, category",
    [
        (httpx.Response(500), ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.Response(429), ErrorCategory.RATE_LIMITED),
        (httpx.Response(200, html="<html>captcha</html>"), ErrorCategory.BLOCKED),
        (httpx.Response(401, json={}), ErrorCategory.INVALID_CREDENTIALS),
    ],
)
def test_a_failure_after_the_renewal_says_that_the_copy_is_used_up(
    answer: httpx.Response, category: ErrorCategory
) -> None:
    site, harness = start()
    site.answers[USERINFO] = answer
    error = failure(lambda: log_in(harness))
    assert (error.category, error.detail_key) == (category, "copy_used")
    assert "used up" in load_texts("en")[DETAILS["copy_used"]]


# --- renewing ---


def test_renewing_keeps_the_account() -> None:
    _, harness = start()
    session = log_in(harness)
    renewed = refresh(harness, session)
    assert renewed == {"access": "access-2-qz", "refresh": "refresh-2-qz", "account": ACCOUNT}
    assert refresh(harness, renewed)["account"] == ACCOUNT
    assert harness.saved[1][1] == renewed


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_renewal_ends_the_session(status: int) -> None:
    site, harness = start()
    session = log_in(harness)
    site.answers[REFRESH] = httpx.Response(status, json={"message": "invented"})
    with pytest.raises(SessionExpired):
        refresh(harness, session)


@pytest.mark.parametrize(
    "answer, category",
    [
        (httpx.Response(500), ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.Response(429), ErrorCategory.RATE_LIMITED),
        (httpx.Response(403, html="<html><body>no</body></html>"), ErrorCategory.BLOCKED),
        (httpx.Response(400, html="<html><body>no</body></html>"), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(302, headers={"location": "/x"}), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, json={"accessToken": "a"}), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, json={"refreshToken": "r"}), ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_what_is_no_refusal(answer: httpx.Response, category: ErrorCategory) -> None:
    site, harness = start()
    session = log_in(harness)
    site.answers[REFRESH] = answer
    saved = len(harness.saved)
    assert failure(lambda: refresh(harness, session)).category is category
    assert len(harness.saved) == saved


@pytest.mark.parametrize("name", ["access", "refresh", "account"])
def test_a_session_that_lacks_something(name: str) -> None:
    _, harness = start()
    session = log_in(harness)
    del session[name]
    sent = len(harness.requests)
    with pytest.raises(SessionExpired):
        fetch(harness, session)
    assert len(harness.requests) == sent


# --- the selected service ---


@pytest.mark.parametrize("selected", [[OTHER], [ACCOUNT, OTHER]])
def test_another_selected_service_stores_nothing(selected: list[str]) -> None:
    site, harness = start()
    session = log_in(harness)
    site.selected = list(selected)
    error = failure(lambda: fetch(harness, session))
    assert (error.category, error.detail_key) == (ErrorCategory.ACTION_REQUIRED, "other_service")
    assert "service" in load_texts("en")[DETAILS["other_service"]]


def test_no_selected_service_is_a_changed_format() -> None:
    error = failure(lambda: read(lambda site: site.selected.extend([ACCOUNT, None])))
    assert error.category is ErrorCategory.FORMAT_CHANGED


# --- the bills ---


def test_the_balance_is_counted_from_the_newest_bill() -> None:
    snapshot = read()
    assert snapshot.complete
    [location] = snapshot.locations
    assert (location.provider_location_id, location.label) == (ACCOUNT, "…1222")
    assert location.balance == Money(6025, "RON")
    assert facts(snapshot)["13"] == BillFacts(
        "13",
        "VDF-13",
        date(2026, 3, 5),
        date(2026, 3, 28),
        Money(6025, "RON"),
        Money(6025, "RON"),
    )
    assert remaining(snapshot) == {"11": 0, "12": 0, "13": 6025}


@pytest.mark.parametrize(
    "balance, expected",
    [
        (80, {"11": 0, "12": 1975, "13": 6025}),
        (150.75, {"11": 4050, "12": 5000, "13": 6025}),
        (200, {"11": 4050, "12": 5000, "13": 6025}),
        (10, {"11": 0, "12": 0, "13": 1000}),
    ],
)
def test_a_balance_spread_over_the_bills(balance: float, expected: dict[str, int]) -> None:
    assert remaining(read(lambda site: setattr(site, "balance", balance))) == expected


def test_a_balance_above_the_bills_shows_as_incomplete() -> None:
    snapshot = read(lambda site: setattr(site, "balance", 200))
    [location] = snapshot.locations
    breakdown = location_breakdown(
        [(item, False) for item in location.bills], location.balance, date(2026, 3, 15)
    )
    assert breakdown.balance_unexplained


@pytest.mark.parametrize("balance", [0, -12.5])
def test_nothing_owed(balance: float) -> None:
    snapshot = read(lambda site: setattr(site, "balance", balance))
    assert remaining(snapshot) == {"11": 0, "12": 0, "13": 0}
    assert not any(item.explicitly_paid for item in facts(snapshot).values())
    assert snapshot.locations[0].balance == Money(round(balance * 100), "RON")


@pytest.mark.parametrize("left", [0, -12.5])
def test_a_credit_may_be_left_to_pay_as_nothing(left: float) -> None:
    rows = [bill("1", "2026-01-05", 40, leftToPay=money(left))]
    assert remaining(read(holding(rows, -12.5))) == {"1": 0}


@pytest.mark.parametrize(
    "issued, expected",
    [("2026-03-11", 0), ("2026-03-12", None), ("2026-03-15", None), ("2026-03-16", None)],
)
def test_a_new_bill_is_not_taken_as_paid(issued: str, expected: int | None) -> None:
    rows = [bill("1", "2026-01-05", 40), bill("2", issued, 30)]
    snapshot = read(holding(rows, 0))
    assert remaining(snapshot) == {"1": 0, "2": expected}
    assert (snapshot.locations[0].balance is None) is (expected is None)


def test_a_credit_note_neither_takes_nor_adds() -> None:
    rows = [bill("1", "2026-01-05", 100), bill("2", "2026-02-05", -20)]
    assert remaining(read(holding(rows, 80))) == {"1": 8000, "2": -2000}


@pytest.mark.parametrize(
    "balance, expected",
    [
        (30, {"1": 0, "2": None, "3": None}),
        (70, {"1": 0, "2": 3000, "3": 4000}),
        (90, {"1": 2000, "2": 3000, "3": 4000}),
    ],
)
def test_two_bills_of_one_day(balance: float, expected: dict[str, int | None]) -> None:
    rows = [
        bill("1", "2026-01-05", 25),
        bill("2", "2026-02-05", 30),
        bill("3", "2026-02-05", 40),
    ]
    assert remaining(read(holding(rows, balance))) == expected


@pytest.mark.parametrize(
    "written, day",
    [
        ("2026-02-05", date(2026, 2, 5)),
        ("05.02.2026", date(2026, 2, 5)),
        ("2026-02-04T22:00:00Z", date(2026, 2, 5)),
        ("2026-02-05T00:00:00", date(2026, 2, 5)),
    ],
)
def test_how_a_date_may_be_written(written: str, day: date) -> None:
    rows = [bill("1", "2026-01-05", 40, billDate=written, paymentDueDate=None)]
    found = facts(read(holding(rows, 0)))["1"]
    assert (found.issue_date, found.due_date) == (day, None)


def test_amounts_as_text() -> None:
    rows = [bill("1", "2026-01-05", 0, amountDue=money("40.50"), leftToPay=money("12.30"))]
    assert remaining(read(holding(rows, "12.30"))) == {"1": 1230}


OLD, RECENT = "2026-02-05", "2026-03-14"
AGED = "2026-03-11"  # four days before


def two(first: float, second: float, issued: str = RECENT) -> list[Row]:
    return [bill("1", OLD, first), bill("2", issued, second)]


THREE = [bill("1", "2026-01-05", 20), bill("2", OLD, 30), bill("3", RECENT, 30)]


@pytest.mark.parametrize(
    "rows, balance, expected",
    [
        (two(50, 60), 50, {"1": None, "2": None}),
        (two(50, 60), 60, {"1": 0, "2": 6000}),
        (two(50, 60), 110, {"1": 5000, "2": 6000}),
        (two(50, 60), 30, {"1": None, "2": None}),
        (two(50, 60), 200, {"1": 5000, "2": 6000}),
        (two(50, 50), 50, {"1": None, "2": None}),
        (two(50, 50), 100, {"1": 5000, "2": 5000}),
        (THREE, 30, {"1": 0, "2": None, "3": None}),
        (THREE, 60, {"1": 0, "2": 3000, "3": 3000}),
    ],
)
def test_a_balance_may_not_yet_include_a_new_bill(
    rows: list[Row], balance: float, expected: dict[str, int | None]
) -> None:
    snapshot = read(holding(rows, balance))
    assert remaining(snapshot) == expected
    # One that may be older than a bill of unknown amount must not stand in for it.
    reported = None if None in expected.values() else Money(round(balance * 100), "RON")
    assert snapshot.locations[0].balance == reported
    assert snapshot.complete


@pytest.mark.parametrize(
    "rows, balance, expected",
    [
        (two(50, 60, AGED), 50, {"1": 0, "2": 5000}),
        (two(50, 60, AGED), 30, {"1": 0, "2": 3000}),
        (two(50, 60, AGED), 200, {"1": 5000, "2": 6000}),
        (two(50, 50, AGED), 50, {"1": 0, "2": 5000}),
    ],
)
def test_from_the_fourth_day_the_balance_includes_the_bill(
    rows: list[Row], balance: float, expected: dict[str, int]
) -> None:
    snapshot = read(holding(rows, balance))
    assert remaining(snapshot) == expected
    assert snapshot.locations[0].balance == Money(round(balance * 100), "RON")


@pytest.mark.parametrize("first", [OLD, "2026-03-13"])
def test_two_bills_of_one_price_a_day_apart(first: str) -> None:
    rows = [bill("1", first, 60), bill("2", "2026-03-14", 60)]
    snapshot = read(holding(rows, 60))
    assert remaining(snapshot) == {"1": None, "2": None}
    assert snapshot.locations[0].balance is None


def test_each_number_of_new_bills_may_be_missing_from_the_balance() -> None:
    # Old 20 and the recent 40 add up to the newest bill.
    rows = [bill("1", OLD, 20), bill("2", "2026-03-13", 40), bill("3", "2026-03-14", 60)]
    assert remaining(read(holding(rows, 60))) == {"1": None, "2": None, "3": None}


@pytest.mark.parametrize("older", [[], [bill("1", OLD, 30)]])
def test_two_new_bills_and_a_balance_that_is_the_newest(older: list[Row]) -> None:
    rows = [*older, bill("2", "2026-03-13", 40), bill("3", "2026-03-14", 60)]
    expected = {item["id"]: 0 for item in rows} | {"3": 6000}
    assert remaining(read(holding(rows, 60))) == expected


@pytest.mark.parametrize("order", [1, -1])
def test_either_of_two_bills_of_one_day_may_be_the_missing_one(order: int) -> None:
    # One of the recent two and the old bill add up to the balance, whichever is listed first.
    same = [bill("2", "2026-03-14", 30), bill("3", "2026-03-14", 20)][::order]
    found = remaining(read(holding([bill("1", OLD, 30), *same], 50)))
    assert found == {"1": None, "2": None, "3": None}


def new_bills(count: int) -> list[Row]:
    """An old bill, and ``count`` issued in the last three days or dated after today."""
    days = ("2026-03-12", "2026-03-15", "2026-03-20")
    return [bill("old", OLD, 40), *(bill(str(n), days[n % 3], 10) for n in range(count))]


def test_ten_new_bills_are_read() -> None:
    assert len(remaining(read(holding(new_bills(10), 100)))) == 11


@pytest.mark.parametrize("balance", [0, 100, 1000])
def test_more_new_bills_are_not_believed(balance: float) -> None:
    error = failure(lambda: read(holding(new_bills(11), balance)))
    assert (error.category, error.detail_key) == (ErrorCategory.FORMAT_CHANGED, "bad_response")


def test_very_many_new_bills_are_refused_quickly() -> None:
    site = Site()
    site.bills, site.balance = new_bills(20_000), 100
    # More than a reply may be long, so it is handed over as read.
    answer = json.loads(json.dumps(site.listed()), parse_float=Decimal)
    start = time.perf_counter()
    error = failure(lambda: vodafone._location(ACCOUNT, vodafone._bills(answer), date(2026, 3, 15)))
    assert time.perf_counter() - start < 1
    assert error.category is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize("written", ["100.000", "1E+2"])
def test_whole_bani_however_written(written: str) -> None:
    def change(site: Site) -> None:
        site.bills, site.balance = [bill("1", OLD, 100)], 100
        content = json.dumps(site.listed()).replace("100", written).encode()
        site.answers[BILLS] = httpx.Response(200, content=content)

    assert remaining(read(change)) == {"1": 10_000}


def unsaid(number: str, issued: str) -> Row:
    """A bill that Vodafone lists before it says its amount."""
    nothing = {"amountDue": None, "leftToPay": None, "paymentStatus": None}
    return bill(number, issued, 0) | nothing


def test_a_new_bill_without_an_amount_is_listed() -> None:
    older = [bill(str(n), f"2025-{7 + n:02}-05", 10) for n in range(1, 6)]
    snapshot = read(holding([unsaid("9", RECENT), *older], 60))
    assert snapshot.complete and len(facts(snapshot)) == 6
    assert facts(snapshot)["9"].total is None
    assert remaining(snapshot) == dict.fromkeys("123459")
    # No sum of the older bills is 60: the balance has the new one in it.
    assert snapshot.locations[0].balance == Money(6000, "RON")


OLD_40 = bill("1", OLD, 40)
NEW_30 = bill("3", "2026-03-01", 30)
BETWEEN = "2026-02-20"


@pytest.mark.parametrize(
    "rows, balance, expected",
    [
        # The older bill may be owed or paid: the balance cannot say.
        ([OLD_40, unsaid("2", AGED)], 65, {"1": None, "2": None}),
        ([OLD_40, unsaid("2", AGED)], 40, {"1": None, "2": None}),
        ([OLD_40, unsaid("2", AGED)], 25, {"1": None, "2": None}),
        ([OLD_40, unsaid("2", AGED)], 500, {"1": None, "2": None}),
        ([OLD_40, unsaid("2", AGED)], 0, {"1": 0, "2": 0}),
        ([OLD_40, unsaid("2", AGED)], -12.5, {"1": 0, "2": 0}),
        # Nothing of the balance is left behind the newer bill.
        ([OLD_40, unsaid("2", BETWEEN), NEW_30], 30, {"1": 0, "2": 0, "3": 3000}),
        ([OLD_40, unsaid("2", BETWEEN), NEW_30], 50, {"1": None, "2": None, "3": 3000}),
        (
            [OLD_40, unsaid("2", BETWEEN), unsaid("3", "2026-03-01")],
            100,
            {"1": None, "2": None, "3": None},
        ),
        # Of the same day: unsure, and only what is beyond the others' amounts is older.
        (
            [OLD_40, bill("2", BETWEEN, 30), unsaid("3", BETWEEN)],
            30,
            {"1": 0, "2": None, "3": None},
        ),
        (
            [OLD_40, bill("2", BETWEEN, 30), unsaid("3", BETWEEN)],
            100,
            {"1": None, "2": None, "3": None},
        ),
    ],
)
def test_what_is_left_beside_a_bill_without_an_amount(
    rows: list[Row], balance: float, expected: dict[str, int | None]
) -> None:
    snapshot = read(holding(rows, balance))
    assert remaining(snapshot) == expected
    assert snapshot.locations[0].balance == Money(round(balance * 100), "RON")


NEW = unsaid("9", RECENT)


@pytest.mark.parametrize(
    "rows, balance, reported",
    [
        # No sum of the newest older bills: the balance has the new one in it.
        ([OLD_40, NEW], 65, True),
        ([OLD_40, NEW], 25, True),
        ([NEW], 65, True),
        ([OLD_40, unsaid("8", "2026-03-13"), NEW], -0.01, False),
        ([OLD_40, bill("8", "2026-03-13", 20), NEW], 65, True),
        # Without the newest alone, the balance could be 40 and the other new one.
        ([OLD_40, unsaid("8", "2026-03-13"), NEW], 65, False),
        # It may be the balance from before the new bill.
        ([OLD_40, NEW], 40, False),
        ([OLD_40, NEW], 0, False),
        ([OLD_40, NEW], -12.5, False),
        ([OLD_40, unsaid("8", "2026-03-13"), NEW], 40, False),
        ([OLD_40, unsaid("2", BETWEEN), NEW], 65, False),
        # An older credit note or two bills of one day: whether it is a sum cannot be told.
        ([OLD_40, bill("2", BETWEEN, -10), NEW], 30, False),
        ([bill("1", OLD, 30), bill("2", OLD, 30), NEW], 30, False),
    ],
)
def test_the_balance_beside_a_new_bill_without_an_amount(
    rows: list[Row], balance: float, reported: bool
) -> None:
    snapshot = read(holding(rows, balance))
    assert facts(snapshot)["9"].remaining is None
    expected = Money(round(balance * 100), "RON") if reported else None
    assert snapshot.locations[0].balance == expected


BILLED = st.lists(
    st.tuples(st.integers(0, 7), st.one_of(st.none(), st.integers(-2, 5))),
    min_size=1,
    max_size=5,
).filter(lambda rows: 1 <= sum(total is None for _, total in rows) <= 2)


def billed(key: str, ago: int, total: int | None) -> vodafone._Bill:
    nothing = Money(0, "RON")
    amount = None if total is None else Money(total, "RON")
    day = date(2026, 3, 15) - timedelta(days=ago)
    return vodafone._Bill(key, key, day, None, amount, amount, nothing)


@settings(max_examples=400, deadline=None)
@given(BILLED, st.integers(-2, 12))
@example([(1, None), (1, 1), (40, 2)], 2)
def test_nothing_is_said_that_another_amount_would_change(
    rows: list[tuple[int, int | None]], balance: int
) -> None:
    today = date(2026, 3, 15)
    bills = [billed(str(number), *row) for number, row in enumerate(rows)]
    said, _ = vodafone._remaining(bills, balance, today)
    unsaid_keys = [item.key for item in bills if item.total is None]
    results: list[dict[str, int | None]] = []
    # From nothing to more than the whole balance: beyond that, nothing changes.
    for amounts in product(range(max(balance, 0) + 2), repeat=len(unsaid_keys)):
        filled = dict(zip(unsaid_keys, amounts, strict=True))
        whole = [
            billed(item.key, rows[int(item.key)][0], filled[item.key])
            if item.key in filled
            else item
            for item in bills
        ]
        results.append(vodafone._remaining(whole, balance, today)[0])
    for key, left in said.items():
        assert left is None or {found[key] for found in results} <= {left, None}, key
    # Settled bills of different days: what is left unknown really depends on the amount.
    if all(ago > 3 for ago, _ in rows) and len({ago for ago, _ in rows}) == len(rows):
        for key, left in said.items():
            every = {found[key] for found in results}
            assert every == {left} if left is not None else len(every) > 1, key


@pytest.mark.parametrize("name", ["amountDue", "leftToPay"])
@pytest.mark.parametrize("gone", [False, True], ids=["null", "missing"])
def test_a_bill_with_one_amount_null_or_no_amount_field(name: str, gone: bool) -> None:
    def change(site: Site) -> None:
        site.bills, site.balance = [bill("1", OLD, 40)], 40
        [row] = site.listed()
        if gone:
            row |= {"amountDue": None, "leftToPay": None}
            del row[name]
        else:
            row[name] = None
        site.answers[BILLS] = httpx.Response(200, json=[row])

    assert failure(lambda: read(change)).category is ErrorCategory.FORMAT_CHANGED


def with_balances(*entries: Any) -> Row:
    return {"financialAccount": {"accountBalance": list(entries)}}


ONE = {"amount": money(60.25)}
DAMAGED: list[Row] = [
    with_balances(),
    with_balances(ONE, ONE),
    with_balances({"amount": money(60.25, "EUR")}),
    with_balances({"amount": money(None)}),
    with_balances({"amount": money(61)}),  # differs from the other bills
    with_balances({}),
    {"financialAccount": None},
    {"leftToPay": money(1)},
    {"leftToPay": money(0)},
    {"leftToPay": None},
    {"leftToPay": money(40.5, "eur")},
    {"amountDue": money(40.5, "EUR")},
    {"amountDue": money(True)},
    {"amountDue": money(40.555)},
    {"amountDue": money(10**12)},
    {"amountDue": 40.5},
    {"billDate": None},
    {"billDate": "2026-13-01"},
    {"billDate": "31.02.2026"},
    {"billDate": "20260105"},
    {"billDate": "0001-01-01T00:00:00Z"},
    {"paymentDueDate": "soon"},
    {"id": ""},
    {"id": None},
    {"billNo": None},
]


@pytest.mark.parametrize("damage", DAMAGED)
def test_a_bill_that_is_not_as_described(damage: Row) -> None:
    def change(site: Site) -> None:
        site.bills[0] = site.bills[0] | damage

    assert failure(lambda: read(change)).category is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    "name",
    ["id", "billNo", "billDate", "paymentDueDate", "amountDue", "leftToPay", "financialAccount"],
)
def test_a_bill_that_lacks_something(name: str) -> None:
    def change(site: Site) -> None:
        row = site.listed()[0]
        del row[name]
        site.answers[BILLS] = httpx.Response(200, json=[row])

    assert failure(lambda: read(change)).category is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize("answer", [{}, [1], "text", None])
def test_bills_that_are_no_list_of_bills(answer: Any) -> None:
    def change(site: Site) -> None:
        site.answers[BILLS] = httpx.Response(200, content=json.dumps(answer).encode())

    assert failure(lambda: read(change)).category is ErrorCategory.FORMAT_CHANGED


def test_the_same_bill_twice_counts_once() -> None:
    def change(site: Site) -> None:
        site.bills.append(dict(site.bills[1]))

    assert remaining(read(change)) == {"11": 0, "12": 0, "13": 6025}
    assert len(read(change).locations[0].bills) == 3


def test_two_bills_under_one_id() -> None:
    def change(site: Site) -> None:
        site.bills.append(site.bills[1] | {"amountDue": money(61)})

    assert failure(lambda: read(change)).category is ErrorCategory.FORMAT_CHANGED


def test_no_bills_say_nothing_about_what_is_owed() -> None:
    snapshot = read(holding([], 0))
    assert (snapshot.locations, snapshot.complete) == ((), False)
    assert snapshot.other_accounts == (OTHER,)


# --- the other accounts ---


def test_the_other_billing_accounts() -> None:
    def change(site: Site) -> None:
        site.roles = [role(THIRD, "Ban"), role(ACCOUNT), role(int(OTHER)), role(THIRD)]

    assert read(change).other_accounts == (THIRD, OTHER)
    assert read(lambda site: setattr(site, "roles", [role(ACCOUNT)])).other_accounts == ()


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={}),
        httpx.Response(403, json={}),
        httpx.Response(404, json={}),
        httpx.Response(200, json={}),
        httpx.Response(200, text="words"),
        httpx.Response(200, json=[1]),
        httpx.Response(200, json=[{"entityId": "1"}]),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[role(OTHER)]),
        httpx.Response(200, json=[role(ACCOUNT), {"entityClass": "BAN"}]),
        httpx.Response(200, json=[role(ACCOUNT), role("")]),
        httpx.Response(200, json=[role(ACCOUNT), role(True)]),
        httpx.Response(500),
        httpx.Response(503, html="<html><body>Maintenance</body></html>"),
    ],
)
def test_other_accounts_that_are_not_told_cost_no_bills(answer: httpx.Response) -> None:
    snapshot = read(lambda site: site.answers.update({ROLES: answer}))
    assert snapshot.other_accounts is None
    assert snapshot.complete and len(snapshot.locations[0].bills) == 3


def test_a_network_failure_at_the_other_accounts_costs_no_bills() -> None:
    site, harness = start()
    session = log_in(harness)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("contact-roles"):
            raise httpx.ConnectError("invented")
        return site.handle(request)

    harness.handler = handle
    snapshot = fetch(harness, session)
    assert snapshot.other_accounts is None and len(snapshot.locations[0].bills) == 3


@pytest.mark.parametrize(
    "answer, category",
    [
        (httpx.Response(429), ErrorCategory.RATE_LIMITED),
        (httpx.Response(200, html="<html>captcha</html>"), ErrorCategory.BLOCKED),
    ],
)
def test_a_refusal_at_the_other_accounts_is_an_error(
    answer: httpx.Response, category: ErrorCategory
) -> None:
    error = failure(lambda: read(lambda site: site.answers.update({ROLES: answer})))
    assert error.category is category


# --- privacy ---


def test_nothing_of_the_account_is_logged_or_shown(caplog: pytest.LogCaptureFixture) -> None:
    configure_logging()
    caplog.set_level(logging.DEBUG)
    site, harness = start()
    session = log_in(harness)
    snapshot = fetch(harness, session)
    site.selected = [OTHER]
    error = failure(lambda: fetch(harness, session))
    shown = caplog.text + "".join(traceback.format_exception(error)) + repr(snapshot.other_accounts)
    assert OTHER not in caplog.text + "".join(traceback.format_exception(error))
    assert "qz" not in shown and ACCOUNT not in caplog.text
    assert OTHER not in repr(snapshot)


# --- what every connector does ---


class TestVodafone(ConnectorContract):
    fetch_rotates_tokens = False
    # The second request of a fetch, for the other accounts, is one the bills do not need.
    optional_fetch_requests = frozenset({2})

    def connector(self) -> Connector:
        self.site = Site()
        return VodafoneConnector()

    def credentials(self) -> Credentials:
        return {"pasted": TEXT}

    def wrong_credentials(self) -> Credentials:
        return {"pasted": json.dumps(PASTED | {"refreshToken": "used"})}

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        return await paste(connector, ctx, credentials["pasted"])

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        return self.site.handle(request)

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "invented"})

    def issued_token(self, response: httpx.Response) -> str | None:
        data = response.json() if response.content.startswith(b"{") else {}
        return data.get("accessToken")


def test_a_bill_id_may_be_a_number() -> None:
    rows = [bill("1", "2026-01-05", 40, id=7, billNo=8)]
    found = facts(read(holding(rows, 0)))["7"]
    assert found.number == "8"


def test_no_other_question_is_answered() -> None:
    _, harness = start()
    question = Challenge("code", "connector.vodafone.paste_tokens")
    error = failure(lambda: harness.run(lambda ctx: harness.connector.answer(ctx, question, TEXT)))
    assert error.detail_key == "unexpected_challenge" and harness.requests == []


@pytest.mark.parametrize("listed", [True, False])
def test_the_account_read_is_named_also_without_bills(listed: bool) -> None:
    snapshot = read(lambda site: None if listed else site.bills.clear())
    assert snapshot.service == ACCOUNT
    assert bool(snapshot.locations) is listed
    assert ACCOUNT not in repr(replace(snapshot, locations=()))
