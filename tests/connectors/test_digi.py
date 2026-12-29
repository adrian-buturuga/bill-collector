"""The Digi connector, against invented pages. Nothing here was sent by the provider."""

import asyncio
import html
import json
import logging
import re
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from contract import ConnectorContract, Harness
from website import open_site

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
from bill_collector.connectors import digi
from bill_collector.connectors.digi import DigiConnector
from bill_collector.connectors.digi_pages import read_bills
from bill_collector.connectors.pages import parse
from bill_collector.connectors.registry import REAL, Registry
from bill_collector.domain.bills import BillFacts
from bill_collector.domain.money import Money
from bill_collector.logs import configure_logging
from bill_collector.storage.repo import AccountState, RunOutcome
from bill_collector.web.signin import DETAILS
from bill_collector.web.translations import load_texts

USER = "owner@example.test"
PASSWORD = "Invented<&>Passw0rd"  # noqa: S105 - not a real one
CODE = "481516"
PHONE_KEY = "0123456789abcdef0123456789abcdef"
MAIL_KEY = "fedcba9876543210fedcba9876543210"
PHONE_LABEL = "0700 000 123"
STREET = "Strada Inventata 1, Orasul Fals"
OTHER_STREET = "Strada Inventata 2, Orasul Fals"
HOME = "address-home_1"
CABIN = "address-cabin_2"

LOGIN = "POST /auth/login"
SEND = "POST /api-post-2fa-send-code"
CHECK = "POST /api-post-2fa-validate-code"
SELECT = "GET /auth/address-select"
CONFIRM = "POST /store/address-confirm-existing"
INVOICES = "GET /my-account/invoices"
DETAIL = "POST /my-account/invoices/details"

# What the real sign-in page always loads, unseen.
SCRIPTS = (
    '<script src="https://www.google.com/recaptcha/api.js?render=invented"></script>'
    '<div class="g-recaptcha" data-size="invisible" data-sitekey="invented"></div>'
)
ASKED = '<div class="g-recaptcha" data-sitekey="invented"></div>'
MAINTENANCE = "<!DOCTYPE html><html><body>Maintenance</body></html>"


def document(body: str, head: str = SCRIPTS) -> str:
    return f"<!DOCTYPE html><html><head>{head}</head><body>{body}</body></html>"


def login_page(extra: str = "") -> str:
    return document(
        '<form><input name="signin-input-email">'
        f'<input name="signin-input-password" type="password">{extra}</form>'
    )


def code_page(phone: bool = True, mail: bool = True) -> str:
    select = (
        '<select name="form-my-account-2fa-send-phone"><option value="">Alege</option>'
        f'<option value="{PHONE_KEY}">{PHONE_LABEL}</option></select>'
    )
    hidden = f'<input type="hidden" name="email-address-confirm" value="{MAIL_KEY}">'
    return document(f"<form>{select if phone else ''}{hidden if mail else ''}</form>")


def address_page(values: tuple[str, ...]) -> str:
    choices = "".join(
        f'<input type="radio" name="address" id="a{n}" value="{value}">'
        f'<label for="a{n}">{street}</label>'
        for n, (value, street) in enumerate(zip(values, (STREET, OTHER_STREET), strict=False))
    )
    return document(f"<form>{choices}</form>")


@dataclass(frozen=True)
class Bill:
    """An invented bill, as the list and its details show it."""

    number: str
    issued: str
    amount: str = "45.00"
    address: str = HOME
    due: str = "25-03-2026"
    rest: str = "0.00"
    status: str = "Achitat&abreve;"

    @property
    def key(self) -> str:
        return f"90{self.number}"


OWED = Bill("004", "01-03-2026", "60.50", rest="60.50", status="Neachitat&abreve;")
PAID = [Bill("003", "01-02-2026"), Bill("002", "01-01-2026", address=CABIN)]


def row(bill: Bill, current: bool, **changes: str) -> str:
    shown = {
        "select": (
            '<div class="my-account-tbl-col select check">'
            f'<button data-invoices-id="{bill.key}">x</button></div>'
            if current
            else ""
        ),
        "date": f'<div class="my-account-tbl-col date">{bill.issued}</div>',
        "description": (
            f'<div class="my-account-tbl-col description">Servicii <span>{bill.due}</span></div>'
        ),
        "amount": f'<div class="my-account-tbl-col amount">{bill.amount} LEI</div>',
        "button": (
            '<div class="my-account-tbl-col actions">'
            '<button class="invoice-details" type="button">Detalii</button></div>'
        ),
    } | changes
    return (
        f'<div class="my-account-tbl-row" data-invoice-address="{bill.address}">'
        f"{''.join(shown.values())}</div>"
    )


def listed(rows: str) -> str:
    return f'<div class="my-account-tbl invented">{rows}</div>'


class Site:
    """Digi's side; each attribute is what requests are answered with."""

    def __init__(self) -> None:
        self.current = [OWED]
        self.archived = list(PAID)
        self.ids: Any = None  # what the configuration lists, if not the bills
        self.addresses: tuple[str, ...] = ()
        self.code_page = code_page()
        self.after_login = "/auth/2fa"
        self.captcha_asked = False
        self.expired = False
        self.page: str | None = None  # instead of the list of bills
        self.details: dict[str, str] = {}
        self.calls: list[str] = []
        self.sent: list[dict[str, str]] = []
        self.renewals = 0

    # --- pages ---

    def bills_page(self) -> str:
        ids = self.ids
        if ids is None:
            ids = [bill.key for bill in (*self.current, *self.archived)]
        config = html.escape(json.dumps([{"id": key} for key in ids]))
        current = listed("".join(row(bill, True) for bill in self.current))
        archived = listed("".join(row(bill, False) for bill in self.archived))
        heading = f"<h3>Facturi curente</h3>{current}" if self.current else ""
        options = (
            '<select><option id="address-all">Toate adresele</option>'
            f'<option id="{HOME}">{STREET}</option>'
            f'<option id="{CABIN}">{OTHER_STREET}</option></select>'
        )
        return document(
            f'<a href="/my-account/profile">Cont</a>{options}{heading}'
            f"<h3>Facturi achitate</h3>{archived}"
            f'<script id="client-invoices-cfg" type="application/json">{config}</script>'
        )

    def detail_page(self, key: str) -> str:
        if key in self.details:
            return self.details[key]
        [bill] = [item for item in (*self.current, *self.archived) if item.key == key]
        return detail(bill)

    # --- requests ---

    def cookie(self) -> str:
        self.renewals += 1
        return f"DGSESS=invented-{self.renewals:04}; Path=/; Secure; Max-Age=7776000"

    def answer(self, status: int = 200, **content: Any) -> httpx.Response:
        return httpx.Response(status, headers={"set-cookie": self.cookie()}, **content)

    def moved(self, to: str) -> httpx.Response:
        return httpx.Response(302, headers={"location": to, "set-cookie": self.cookie()})

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.digi.ro"
        call = f"{request.method} {request.url.path}"
        self.calls.append(call)
        form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
        if call == LOGIN:
            given = (form.get("signin-input-email"), form.get("signin-input-password"))
            if given != (USER, PASSWORD) or self.captcha_asked:
                return self.moved("/auth/login?error=1")
            return self.moved(self.after_login)
        if call == "GET /auth/login":
            return self.answer(html=login_page(ASKED if self.captcha_asked else ""))
        if self.expired:
            return self.moved("/auth/login?redirectTo=%2F")
        if call in (SEND, CHECK, CONFIRM):
            return self._sent(call, form)
        if call == "GET /auth/2fa":
            return self.answer(html=self.code_page)
        if call == SELECT:
            if not self.addresses:
                return self.moved("/")
            return self.answer(html=address_page(self.addresses))
        assert request.headers["cookie"].startswith("DGSESS=invented-")
        return self._bills(request, call, form)

    def _sent(self, call: str, form: dict[str, str]) -> httpx.Response:
        self.sent.append(form)
        if call == SEND:
            return self.answer(text="")
        if call == CHECK:
            worked = form["code"] == CODE
            return self.answer(json={"success": worked, "message": "invented"})
        return self.answer(json={"success": True})

    def _bills(self, request: httpx.Request, call: str, form: dict[str, str]) -> httpx.Response:
        if call == INVOICES:
            return self.answer(html=self.page if self.page is not None else self.bills_page())
        assert call == DETAIL
        key = request.url.params["invoice_id"]
        assert form["id"] == key
        return self.answer(html=self.detail_page(key))


def detail(bill: Bill, **changes: str) -> str:
    shown = {
        "title": f"<h4>Factura INV-{bill.number}<br>din data de {bill.issued}</h4>",
        "address": f'<div class="x">Adresa: <span>{STREET}</span></div>',
        "item": (
            '<div class="popup-content-item"><h5 class="popup-content-item-header">Internet '
            f'<span class="popup-content-item-price">{bill.amount} LEI</span></h5></div>'
        ),
        "total": f'<div class="x total">Total: <span>{bill.amount} LEI</span></div>',
        "rest": f'<div class="x remaining">Rest: <span>{bill.rest} LEI</span></div>',
        "status": f'<div class="x status">Status: <span>{bill.status}</span></div>',
    } | changes
    return (
        '<div class="invented popup-overlay popup-invoices"><div class="popup-content">'
        f'<div class="popup-content-details">{"".join(shown.values())}</div></div></div>'
    )


# --- the contract ---


def answer_to(challenge: Challenge) -> str:
    return CODE if challenge.kind == "code" else "0"


async def sign_in_fully(connector: Connector, ctx: Context, credentials: Credentials) -> Session:
    result = await connector.login(ctx, credentials)
    while isinstance(result, Challenge):
        result = await connector.answer(ctx, result, answer_to(result))
    return result


class TestContract(ConnectorContract):
    supports_refresh = False

    def connector(self) -> Connector:
        site = Site()
        site.addresses = ("71001",)
        connector = DigiConnector()
        connector.site = site  # type: ignore[attr-defined]
        return connector

    def credentials(self) -> Credentials:
        return {"username": USER, "password": PASSWORD}

    def wrong_credentials(self) -> Credentials:
        return {"username": USER, "password": "another"}

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        site: Site = connector.site  # type: ignore[attr-defined]
        return site.handle(request)

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/auth/login"})

    def issued_token(self, response: httpx.Response) -> str | None:
        found = re.match(r"DGSESS=([\w-]+)", response.headers.get("set-cookie", ""))
        return found[1] if found else None

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        return await sign_in_fully(connector, ctx, credentials)


# --- helpers ---


def start(change: Callable[[Site], None] | None = None) -> tuple[Site, Harness]:
    site = Site()
    if change:
        change(site)
    return site, Harness(DigiConnector(), site.handle)


def log_in(harness: Harness, password: str = PASSWORD) -> Session | Challenge:
    credentials = {"username": USER, "password": password}
    return harness.run(lambda ctx: harness.connector.login(ctx, credentials))


def reply(harness: Harness, challenge: Session | Challenge, text: str) -> Session | Challenge:
    assert isinstance(challenge, Challenge)
    return harness.run(lambda ctx: harness.connector.answer(ctx, challenge, text))


def signed_in(harness: Harness) -> Session:
    return harness.run(
        lambda ctx: sign_in_fully(harness.connector, ctx, {"username": USER, "password": PASSWORD})
    )


def fetch(harness: Harness, session: Session) -> Snapshot:
    return harness.run(lambda ctx: harness.connector.fetch(ctx, session))


def read(change: Callable[[Site], None] | None = None) -> Snapshot:
    site, harness = start()
    session = signed_in(harness)
    if change:
        change(site)
    return fetch(harness, session)


def refused(action: Callable[[], object]) -> ErrorCategory:
    with pytest.raises(ConnectorError) as caught:
        action()
    return caught.value.category


def format_changed(change: Callable[[Site], None]) -> None:
    assert refused(lambda: read(change)) is ErrorCategory.FORMAT_CHANGED


def bills_of(snapshot: Snapshot) -> dict[str, BillFacts]:
    return {bill.provider_bill_id: bill for item in snapshot.locations for bill in item.bills}


def ron(minor: int) -> Money:
    return Money(minor, "RON")


# --- manifest ---


def test_the_manifest() -> None:
    manifest = DigiConnector.manifest
    assert (manifest.id, manifest.name) == ("digi", "Digi")
    assert manifest.hosts == frozenset({"www.digi.ro"})
    assert [(item.name, item.secret) for item in manifest.fields] == [
        ("username", False),
        ("password", True),
    ]
    assert manifest.interactive_login and not manifest.keeps_credentials
    assert manifest.keep_alive is None
    assert REAL["digi"] is DigiConnector
    assert Registry(enable_simulated=False, providers=["digi"]).offers("digi")


# --- signing in ---


def test_the_steps_of_a_sign_in() -> None:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001", "71002")))
    channel = log_in(harness)
    assert isinstance(channel, Challenge)
    assert (channel.kind, channel.sends_code) == ("choice", True)
    assert [label for _, label in channel.options] == ["SMS ...123", "E-mail"]
    assert site.calls == [LOGIN, "GET /auth/2fa"] and not site.sent

    code = reply(harness, channel, "0")
    assert isinstance(code, Challenge)
    assert (code.kind, code.sends_code) == ("code", False)
    assert site.sent == [{"action": "myAccount2FASend", "phone": PHONE_KEY}]

    address = reply(harness, code, CODE)
    assert isinstance(address, Challenge)
    assert (address.kind, address.sends_code) == ("choice", False)
    assert [label for _, label in address.options] == [STREET, OTHER_STREET]
    assert site.sent[-1] == {
        "action": "myAccount2FAVerify",
        "phone": PHONE_KEY,
        "code": CODE,
    }

    session = reply(harness, address, "1")
    assert site.sent[-1] == {"address": "71002"}  # the empty field is left out by parse_qs
    assert isinstance(session, dict) and session.keys() == {"cookies"}
    [cookie] = session["cookies"]
    assert (cookie["name"], cookie["domain"]) == ("DGSESS", "www.digi.ro")
    assert site.calls == [LOGIN, "GET /auth/2fa", SEND, CHECK, SELECT, CONFIRM]


def test_another_code_starts_with_the_latest_cookies() -> None:
    _, harness = start()
    channel = log_in(harness)
    reply(harness, channel, "0")
    assert isinstance(channel, Challenge)
    assert channel.state["cookies"][0]["value"] == "invented-0003"


def test_a_code_by_email_and_no_address_to_choose() -> None:
    site, harness = start()
    session = reply(harness, reply(harness, log_in(harness), "1"), f" {CODE[:3]} {CODE[3:]} ")
    assert site.sent[0] == {"action": "myAccount2FASend", "email-address-confirm": MAIL_KEY}
    assert site.sent[1]["code"] == CODE
    assert isinstance(session, dict) and site.calls[-1] == SELECT


@pytest.mark.parametrize(("phone", "mail"), [(True, False), (False, True)])
def test_one_place_for_the_code_still_takes_a_click(phone: bool, mail: bool) -> None:
    site, harness = start(lambda s: setattr(s, "code_page", code_page(phone, mail)))
    channel = log_in(harness)
    assert isinstance(channel, Challenge) and len(channel.options) == 1
    assert not site.sent and SEND not in site.calls


def test_one_address_still_takes_a_click() -> None:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001",)))
    address = reply(harness, reply(harness, log_in(harness), "0"), CODE)
    assert isinstance(address, Challenge) and len(address.options) == 1
    assert CONFIRM not in site.calls


def test_a_phone_in_a_hidden_field() -> None:
    page = document(f'<form><input type="hidden" name="phone" value="{PHONE_KEY}"></form>')
    site, harness = start(lambda s: setattr(s, "code_page", page))
    channel = log_in(harness)
    assert isinstance(channel, Challenge) and channel.options == (("0", "SMS"),)
    reply(harness, channel, "0")
    assert site.sent == [{"action": "myAccount2FASend", "phone": PHONE_KEY}]


def test_a_sign_in_without_a_code() -> None:
    site, harness = start(lambda s: setattr(s, "after_login", "/"))
    assert isinstance(log_in(harness), dict)
    assert site.calls == [LOGIN, SELECT]


def test_a_wrong_password() -> None:
    site, harness = start()
    with pytest.raises(ConnectorError) as caught:
        log_in(harness, "another")
    assert caught.value.category is ErrorCategory.INVALID_CREDENTIALS
    assert caught.value.detail_key == "rejected"
    assert site.calls == [LOGIN, "GET /auth/login"]


def test_a_captcha_that_is_asked_for() -> None:
    _, harness = start(lambda s: setattr(s, "captcha_asked", True))
    with pytest.raises(ConnectorError) as caught:
        log_in(harness)
    assert caught.value.category is ErrorCategory.BLOCKED
    assert DETAILS[caught.value.detail_key] == "detail.captcha"
    for language in ("en", "ro"):
        assert "captcha" in load_texts(language)["detail.captcha"].lower()


def test_a_wrong_code_may_be_typed_again() -> None:
    site, harness = start()
    code = reply(harness, log_in(harness), "0")
    assert isinstance(code, Challenge)
    with pytest.raises(ConnectorError) as caught:
        reply(harness, code, "000000")
    assert caught.value.category is ErrorCategory.INVALID_CREDENTIALS
    assert DETAILS[caught.value.detail_key] == "detail.wrong_code"
    # The retry carries what the refused attempt was given.
    assert code.state["cookies"][0]["value"] == "invented-0004"
    assert isinstance(reply(harness, code, CODE), dict)
    assert site.calls.count(SEND) == 1


@pytest.mark.parametrize(
    ("response", "category"),
    [
        (httpx.Response(400, json={"success": False}), ErrorCategory.INVALID_CREDENTIALS),
        (httpx.Response(401, json={}), ErrorCategory.INVALID_CREDENTIALS),
        (httpx.Response(200, json={"success": "false"}), ErrorCategory.INVALID_CREDENTIALS),
        (httpx.Response(200, html=code_page()), ErrorCategory.INVALID_CREDENTIALS),
        (
            httpx.Response(302, headers={"location": "/auth/2fa"}),
            ErrorCategory.INVALID_CREDENTIALS,
        ),
        (httpx.Response(401, html=MAINTENANCE), ErrorCategory.BLOCKED),
        (httpx.Response(200, html=MAINTENANCE), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, json={"message": "?"}), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, json=[True]), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, text="ok"), ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_what_the_check_of_a_code_may_answer(
    response: httpx.Response, category: ErrorCategory
) -> None:
    site, harness = start()
    code = reply(harness, log_in(harness), "0")
    harness.handler = lambda request: (
        response if request.url.path.endswith("validate-code") else site.handle(request)
    )
    assert refused(lambda: reply(harness, code, CODE)) is category


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "/auth/login"}),
        httpx.Response(200, html=login_page()),
    ],
)
@pytest.mark.parametrize("step", ["send-code", "validate-code", "address-select", "confirm"])
def test_a_sign_in_that_digi_ends(step: str, response: httpx.Response) -> None:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001",)))

    def handle(request: httpx.Request) -> httpx.Response:
        if step in request.url.path:
            return response
        return site.handle(request)

    harness.handler = handle
    with pytest.raises(SessionExpired):
        signed_in(harness)


@pytest.mark.parametrize(
    "answer",
    [{"json": {"success": False}}, {"json": {"success": "false"}}],
    ids=["boolean", "text"],
)
def test_a_code_that_was_not_sent(answer: dict[str, Any]) -> None:
    site, harness = start()
    channel = log_in(harness)
    harness.handler = lambda request: httpx.Response(200, **answer)
    assert refused(lambda: reply(harness, channel, "0")) is ErrorCategory.PROVIDER_UNAVAILABLE


@pytest.mark.parametrize(
    "change",
    [
        lambda s: setattr(s, "code_page", document("<form></form>")),
        lambda s: setattr(s, "code_page", document("")),
        lambda s: setattr(s, "after_login", "/auth/other"),
    ],
    ids=["no destination", "empty", "unknown step"],
)
def test_a_page_that_is_none_of_these(change: Callable[[Site], None]) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/other":
            return httpx.Response(200, html=document("Maintenance"))
        return site.handle(request)

    site, harness = start(change)
    harness.handler = handle
    assert refused(lambda: log_in(harness)) is ErrorCategory.FORMAT_CHANGED
    assert SEND not in site.calls


def test_a_redirect_to_another_site_is_not_followed() -> None:
    site, harness = start(lambda s: setattr(s, "after_login", "https://pay.invalid/auth/x"))
    assert refused(lambda: log_in(harness)) is ErrorCategory.FORMAT_CHANGED
    assert site.calls == [LOGIN]


@pytest.mark.parametrize(
    ("challenge", "text"),
    [
        (Challenge("choice", "connector.other", state={"cookies": []}), "0"),
        (Challenge("choice", "connector.digi.choose_channel"), "0"),
        (Challenge("choice", "connector.digi.choose_channel", state={"cookies": []}), "0"),
        (Challenge("code", "connector.digi.enter_code"), CODE),
    ],
)
def test_a_question_that_was_not_asked(challenge: Challenge, text: str) -> None:
    _, harness = start()
    assert refused(lambda: reply(harness, challenge, text)) is ErrorCategory.FORMAT_CHANGED
    assert not harness.requests


def test_nothing_private_is_shown(caplog: pytest.LogCaptureFixture) -> None:
    configure_logging()
    caplog.set_level(logging.DEBUG)
    _, harness = start(lambda s: setattr(s, "addresses", ("71001",)))
    seen: list[str] = []
    result = log_in(harness)
    while isinstance(result, Challenge):
        assert PASSWORD not in json.dumps(result.state)
        # The choices of an address are shown to the owner, who has to tell them apart.
        seen.append(repr(result).replace(repr(result.options), ""))
        result = reply(harness, result, answer_to(result))
    fetch(harness, result)
    with pytest.raises(ConnectorError) as caught:
        log_in(harness, "another")
    seen += traceback.format_exception(caught.value)
    written = caplog.text + "".join(seen)
    for private in (PASSWORD, CODE, PHONE_KEY, MAIL_KEY, PHONE_LABEL, STREET, USER, "INV-004"):
        assert private not in written
    assert set(result) == {"cookies"}
    assert PASSWORD not in json.dumps(result)


# --- bills ---


def test_what_the_bills_say() -> None:
    snapshot = read()
    assert snapshot.complete
    home, cabin = snapshot.locations
    assert (home.provider_location_id, home.label, home.balance) == (HOME, STREET, None)
    assert (cabin.provider_location_id, cabin.label) == (CABIN, OTHER_STREET)
    bills = bills_of(snapshot)
    assert bills["90004"] == BillFacts(
        provider_bill_id="90004",
        number="INV-004",
        issue_date=date(2026, 3, 1),
        due_date=date(2026, 3, 25),
        total=ron(6050),
        remaining=ron(6050),
        provider_status="Neachitat\u0103",
    )
    # The newest paid ones were looked at, so their numbers are known.
    assert bills["90003"] == BillFacts(
        provider_bill_id="90003",
        number="INV-003",
        issue_date=date(2026, 2, 1),
        due_date=date(2026, 3, 25),
        total=ron(4500),
        remaining=ron(0),
        explicitly_paid=True,
    )
    assert bills["90002"] == replace(
        bills["90003"],
        provider_bill_id="90002",
        number="INV-002",
        issue_date=date(2026, 1, 1),
    )
    assert cabin.bills == (bills["90002"],)


def test_only_what_is_needed_is_asked_for() -> None:
    site, harness = start()
    session = signed_in(harness)
    site.calls.clear()
    fetch(harness, session)
    assert site.calls == [INVOICES, DETAIL, DETAIL, DETAIL]


def test_an_address_without_a_name_in_the_list() -> None:
    def change(site: Site) -> None:
        site.current = []
        site.archived = [Bill("009", "01-03-2026", address="address-strada_noua")]

    snapshot = read(change)
    assert [item.label for item in snapshot.locations] == ["strada noua"]


def test_nothing_to_pay_has_no_current_section() -> None:
    snapshot = read(lambda s: s.current.clear())
    assert snapshot.complete
    assert [bill.remaining for bill in bills_of(snapshot).values()] == [ron(0), ron(0)]


def test_current_bills_and_no_paid_ones() -> None:
    snapshot = read(lambda s: s.archived.clear())
    assert list(bills_of(snapshot)) == ["90004"]


@pytest.mark.parametrize("current", [[OWED], []], ids=["with current", "without"])
@pytest.mark.parametrize(
    "ids",
    [
        ["90004", "90003", "90002", "90001"],
        ["90004", "90003"],
        ["90004", "90003", "90003"],
        ["90004", "90003", None],
        ["90004", "90003", ""],
        ["90004", "90003", "9 2"],
        ["90004", "90003", True],
    ],
)
def test_ids_that_do_not_match_the_rows(current: list[Bill], ids: list[Any]) -> None:
    def change(site: Site) -> None:
        site.current = list(current)
        site.ids = ids if current else ids[1:]

    format_changed(change)


def test_a_current_bill_overlooked_is_not_nothing_to_pay() -> None:
    """The row is there, but no longer in a form that is recognised."""

    def change(site: Site) -> None:
        page = site.bills_page()
        owed = row(OWED, True)
        site.page = page.replace(owed, owed.replace("my-account-tbl-row", "new-row"))

    format_changed(change)

    def without_section(site: Site) -> None:
        change(site)
        assert site.page is not None
        site.page = site.page.replace("Facturi curente", "Restante")

    format_changed(without_section)


@pytest.mark.parametrize(
    "replacement",
    [
        ("Facturi achitate", "Istoric"),
        ("Facturi curente", "De plat&abreve;"),
        ('id="client-invoices-cfg"', 'id="other"'),
        ('type="application/json">[', 'type="application/json">{'),
        (f'data-invoice-address="{CABIN}"', 'data-invoice-address=""'),
    ],
    ids=["no paid heading", "no current heading", "no configuration", "not a list", "no address"],
)
def test_a_list_that_cannot_be_read(replacement: tuple[str, str]) -> None:
    def change(site: Site) -> None:
        page = site.bills_page()
        assert replacement[0] in page
        site.page = page.replace(*replacement)

    format_changed(change)


def test_no_bill_in_either_list() -> None:
    def change(site: Site) -> None:
        site.current, site.archived = [], []

    format_changed(change)


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize(
    "changes",
    [
        {"date": ""},
        {"date": '<div class="my-account-tbl-col date">1.03.2026</div>'},
        {"date": '<div class="my-account-tbl-col date">31-02-2026</div>'},
        {"description": ""},
        {"amount": ""},
        {"amount": '<div class="my-account-tbl-col amount">60,50 LEI</div>'},
        {"amount": '<div class="my-account-tbl-col amount">1.234,56 LEI</div>'},
        {"amount": '<div class="my-account-tbl-col amount">60.5 LEI</div>'},
        {"amount": '<div class="my-account-tbl-col amount">6050 LEI</div>'},
        {"amount": '<div class="my-account-tbl-col amount">60.50</div>'},
        {"amount": '<div class="my-account-tbl-col amount">60.50 EUR</div>'},
        {"amount": '<div class="my-account-tbl-col amount">9999999999.00 LEI</div>'},
    ],
)
def test_a_row_that_cannot_be_read(current: bool, changes: dict[str, str]) -> None:
    def change(site: Site) -> None:
        bill = OWED if current else PAID[0]
        page = site.bills_page()
        site.page = page.replace(row(bill, current), row(bill, current, **changes))

    format_changed(change)


@pytest.mark.parametrize(
    "select",
    [
        "",
        '<div class="my-account-tbl-col select check"><button>x</button></div>',
        '<div><i data-invoices-id="1"></i><i data-invoices-id="2"></i></div>',
    ],
)
def test_a_current_row_without_its_id(select: str) -> None:
    def change(site: Site) -> None:
        page = site.bills_page()
        site.page = page.replace(row(OWED, True), row(OWED, True, select=select))

    format_changed(change)


def test_a_paid_row_with_an_id() -> None:
    def change(site: Site) -> None:
        page = site.bills_page()
        site.page = page.replace(row(PAID[0], False), row(PAID[0], True))

    format_changed(change)


@pytest.mark.parametrize(
    "due", ["curand", "31-02-2026", "01-03-2026 - 15-03-2026", "Emis&abreve; 01-03-2026", ""]
)
def test_a_due_date_that_cannot_be_read_keeps_the_bill_unpaid(due: str) -> None:
    bill = bills_of(read(lambda s: setattr(s, "current", [replace(OWED, due=due)])))["90004"]
    assert (bill.due_date, bill.remaining) == (None, ron(6050))


def test_a_due_date_with_its_label() -> None:
    due = "Scaden&tcedil;&abreve;: 20-03-2026"
    bill = bills_of(read(lambda s: setattr(s, "current", [replace(OWED, due=due)])))["90004"]
    assert bill.due_date == date(2026, 3, 20)


@pytest.mark.parametrize(
    "changes",
    [
        {"title": ""},
        {"title": "<h2>Factura INV-004 din data de 02-03-2026</h2>"},
        {"total": ""},
        {"total": "<div><span>Total</span><span>60.51 LEI</span></div>"},
        {"total": "<div><span>Total</span><span>60,50 LEI</span></div>"},
        {"rest": ""},
        {"rest": "<div><span>Rest</span></div>"},
        {"rest": "<div><span>Rest</span><span>0 LEI</span></div>"},
        {"rest": "<div><p>Rest</p><p>60.50 LEI</p><p>Rest</p><p>0.00 LEI</p></div>"},
    ],
)
def test_details_that_cannot_be_read_or_differ(changes: dict[str, str]) -> None:
    format_changed(lambda s: s.details.update({OWED.key: detail(OWED, **changes)}))


@pytest.mark.parametrize(
    "other",
    [
        detail(replace(PAID[0], amount="45.01")),
        detail(replace(PAID[0], issued="02-02-2026")),
        detail(replace(PAID[0], rest="45.00")),
        MAINTENANCE,
    ],
    ids=["amount", "date", "something left", "no details"],
)
def test_the_newest_paid_bill_has_to_agree_with_its_row(other: str) -> None:
    format_changed(lambda s: s.details.update({PAID[0].key: other}))


def test_the_newest_is_found_by_its_date() -> None:
    def change(site: Site) -> None:
        site.current.clear()
        site.archived = [PAID[1], PAID[0]]
        site.details[PAID[0].key] = detail(replace(PAID[0], amount="1.00"))

    format_changed(change)


@pytest.mark.parametrize(
    ("status", "remaining"),
    [("Achitat&abreve;", ron(0)), ("Neachitat&abreve;", None), ("", None)],
)
def test_a_current_bill_with_nothing_left_has_to_be_called_paid(
    status: str, remaining: Money | None
) -> None:
    owed = replace(OWED, rest="0.00", status=status)
    bill = bills_of(read(lambda s: setattr(s, "current", [owed])))["90004"]
    assert (bill.remaining, bill.explicitly_paid) == (remaining, False)


def many(count: int) -> list[Bill]:
    return [replace(OWED, number=f"{100 + n}") for n in range(count)]


def test_at_most_40_requests() -> None:
    site, harness = start()
    session = signed_in(harness)
    site.current = many(36)
    site.archived = [*PAID, Bill("001", "01-12-2025"), Bill("000", "01-11-2025")]
    site.calls.clear()
    snapshot = fetch(harness, session)
    assert snapshot.complete and len(site.calls) == 40
    # One more, and the paid bills can no longer be compared with their details.
    site.current = many(37)
    site.calls.clear()
    assert refused(lambda: fetch(harness, session)) is ErrorCategory.FORMAT_CHANGED
    assert len(site.calls) <= 40
    # Without paid bills, what was not read is left out.
    site.current = [*many(39), replace(OWED, number="500", address=CABIN)]
    site.archived = []
    site.calls.clear()
    snapshot = fetch(harness, session)
    assert not snapshot.complete and len(site.calls) == 40
    # An address that could not be read in full is left out.
    assert [item.provider_location_id for item in snapshot.locations] == [HOME]


# --- the page that was seen, and pages that are not as expected ---


def test_the_page_that_was_seen() -> None:
    """Nothing to pay: no current section, as many IDs as rows, an unseen captcha."""
    paid = [Bill(f"{n:03}", f"01-{n:02}-2026") for n in range(5, 0, -1)]
    site, harness = start()
    site.current, site.archived = [], paid
    page = site.bills_page()
    assert "Facturi curente" not in page and "recaptcha" in page
    snapshot = fetch(harness, signed_in(harness))
    assert snapshot.complete
    assert [(bill.number, bill.remaining) for bill in bills_of(snapshot).values()] == [
        ("INV-005", ron(0)),
        ("INV-004", ron(0)),
        ("INV-003", ron(0)),
        (None, ron(0)),
        (None, ron(0)),
    ]
    assert site.calls.count(DETAIL) == 3


CHANGED = document('<a href="/my-account/x">Cont</a><p>Nou</p>')


@pytest.mark.parametrize(
    "page", [CHANGED, document("<p>Nou</p>")], ids=["of the site", "without links"]
)
def test_a_changed_list_is_not_bot_protection(page: str) -> None:
    format_changed(lambda s: setattr(s, "page", page))


@pytest.mark.parametrize(
    "page",
    [CHANGED, document("<p>nou</p>"), "<div><p>nou</p></div>"],
    ids=["of the site", "without links", "fragment"],
)
def test_changed_details_are_not_bot_protection(page: str) -> None:
    format_changed(lambda s: s.details.update({OWED.key: page}))


@pytest.mark.parametrize(
    "page",
    [
        document("<p>Nou</p>" + ASKED),
        document("<p>Nou</p>Incapsula"),
        document("<p>Nou</p>", head='<script src="/cf-chl.js"></script>'),
    ],
    ids=["captcha", "incapsula", "cloudflare"],
)
def test_bot_protection_is_still_blocked(page: str) -> None:
    site, harness = start()
    session = signed_in(harness)
    harness.handler = lambda request: httpx.Response(200, html=page)
    assert refused(lambda: fetch(harness, session)) is ErrorCategory.BLOCKED


@pytest.mark.parametrize(
    "body",
    ["<p>Rezolvati CAPTCHA pentru a continua</p>", "<p><br>captcha</p>"],
    ids=["text", "tail"],
)
@pytest.mark.parametrize("head", [SCRIPTS, ""], ids=["with the script", "without"])
def test_a_captcha_named_in_words_is_blocked(body: str, head: str) -> None:
    page = document(body, head=head)
    assert refused(lambda: read(lambda s: setattr(s, "page", page))) is ErrorCategory.BLOCKED


def test_a_captcha_named_only_in_a_script_is_a_changed_page() -> None:
    page = document("<p>Nou</p><script>var captcha = 1;</script>")
    format_changed(lambda s: setattr(s, "page", page))


def test_a_page_of_the_site_may_name_a_captcha() -> None:
    format_changed(lambda s: setattr(s, "page", document('<a href="/auth/logout">x</a>' + ASKED)))


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(200, html=code_page()), SessionExpired),
        (httpx.Response(200, html=document("<p>Nou</p>")), SessionExpired),
    ],
    ids=["code page", "changed"],
)
def test_a_code_asked_for_again_after_the_address_steps(
    answer: httpx.Response, expected: type[Exception]
) -> None:
    site, harness = start()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/address-select":
            return httpx.Response(302, headers={"location": "/auth/2fa"})
        if request.url.path == "/auth/2fa" and CHECK in site.calls:
            return answer
        return site.handle(request)

    harness.handler = handle
    with pytest.raises(expected):
        signed_in(harness)


def under(heading: str) -> Callable[[Site], None]:
    """An unpaid bill, listed with its ID in its place, under a heading after the paid ones."""

    def change(site: Site) -> None:
        # Older than the newest three, which are compared whatever the layout.
        old = Bill("001", "01-12-2025", "99.00", rest="99.00", status="Neachitat&abreve;")
        site.current, site.archived = [], [*PAID, Bill("000", "15-12-2025"), old]
        page = site.bills_page()
        site.page = page.replace(row(old, False), heading + row(old, False))

    return change


@pytest.mark.parametrize(
    "heading",
    [
        "<h3>Facturi restante</h3>",
        "<div>Restante</div>",
        '</div><h3>Facturi restante</h3><div class="my-account-tbl">',
        '</div><div class="my-account-tbl">',
    ],
    ids=["in the list", "other words", "own list", "second list"],
)
def test_an_unpaid_bill_under_another_heading_is_not_paid(heading: str) -> None:
    format_changed(under(heading))


YEARS = [Bill(f"{n:03}", f"01-{n:02}-2026") for n in range(6, 0, -1)]


def wrapped(rows: list[str]) -> str:
    return "".join(map(listed, rows))


LAYOUTS: dict[str, Callable[[list[str]], str]] = {
    "year": lambda r: listed("".join(r[:4]) + "<div>2025</div>" + "".join(r[4:])),
    "two lists": lambda r: listed("".join(r[:4])) + listed("".join(r[4:])),
    "own wrappers": wrapped,
    "bare heading": lambda r: listed("".join(r)),
    "sentence": lambda r: (
        "<p>Facturile achitate online apar in 24 de ore.</p>" + listed("".join(r))
    ),
    "column titles": lambda r: "<h5>Data</h5><h5>Suma</h5>" + listed("".join(r)),
}


def paid_history(layout: str, bills: list[Bill]) -> Callable[[Site], None]:
    def change(site: Site) -> None:
        site.current, site.archived = [], bills
        page = site.bills_page()
        rows = [row(bill, False) for bill in bills]
        heading, shown = "<h3>Facturi achitate</h3>", LAYOUTS[layout](rows)
        replaced = heading + shown
        if layout == "bare heading":
            replaced = f"<div>Facturi achitate{shown}</div>"
        assert heading + listed("".join(rows)) in page
        site.page = page.replace(heading + listed("".join(rows)), replaced)

    return change


@pytest.mark.parametrize(
    "heading",
    [
        "<span>Restante si</span> <b>Facturi achitate</b>",
        "Restante din anii trecuti si <b>Facturi achitate</b>",
        "<span>Restante din anii trecuti si</span> Facturi achitate",
        "<a>Restante din anii trecuti si</a> <b>Facturi achitate</b>",
        "<label>Restante din anii trecuti si</label> Facturi achitate",
    ],
)
def test_words_beside_a_heading_in_the_wrapper_of_the_rows(heading: str) -> None:
    def change(site: Site) -> None:
        paid_history("bare heading", YEARS)(site)
        assert site.page is not None
        site.page = site.page.replace("<div>Facturi achitate", f"<div>{heading}")

    site, snapshot = fetched(change)
    assert snapshot.complete and site.calls.count(DETAIL) == 6


@pytest.mark.parametrize(
    "unit",
    ["<h3>Facturi achitate</h3>", "<b>Facturi achitate</b> ", "Facturi achitate<br>"],
)
def test_many_headings_in_one_element_are_read_quickly(unit: str) -> None:
    script = (
        "import sys, time\n"
        "from bill_collector.connectors.base import ConnectorError\n"
        "from bill_collector.connectors.digi_pages import read_bills\n"
        "from bill_collector.connectors.pages import parse\n"
        "page = parse('<div>' + sys.argv[1] * 20_000 + '</div>')\n"
        "started = time.process_time()\n"
        "try:\n"
        "    read_bills(page)\n"
        "except ConnectorError:\n"
        "    pass\n"
        "assert time.process_time() - started < 5\n"
    )
    # In its own process: a reader that goes quadratic cannot be interrupted from here.
    subprocess.run([sys.executable, "-c", script, unit], check=True, timeout=60)


def fetched(change: Callable[[Site], None]) -> tuple[Site, Snapshot]:
    site, harness = start()
    session = signed_in(harness)
    change(site)
    site.calls.clear()
    return site, fetch(harness, session)


@pytest.mark.parametrize(
    ("layout", "reads"),
    [
        ("year", 5),
        ("two lists", 5),
        ("own wrappers", 6),
        ("bare heading", 3),
        ("sentence", 6),
        ("column titles", 6),
    ],
)
def test_layouts_of_the_paid_history(layout: str, reads: int) -> None:
    site, snapshot = fetched(paid_history(layout, YEARS))
    assert snapshot.complete
    assert [bill.remaining for bill in bills_of(snapshot).values()] == [ron(0)] * 6
    # The newest three, and every row after the first interruption.
    assert site.calls.count(DETAIL) == reads


@pytest.mark.parametrize("layout", [name for name in LAYOUTS if name != "bare heading"])
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "<div>Status: <span>Neachitat&abreve;</span></div>"},
        {"rest": "<div>Rest: <span>45.00 LEI</span></div>"},
        {"total": "<div>Total: <span>46.00 LEI</span></div>"},
        {"title": "<h4>Factura INV-001 din data de 02-01-2026</h4>"},
    ],
    ids=["called unpaid", "something left", "amount", "date"],
)
def test_every_row_after_an_interruption_has_to_agree(layout: str, changes: dict[str, str]) -> None:
    def change(site: Site) -> None:
        paid_history(layout, YEARS)(site)
        site.details[YEARS[-1].key] = detail(YEARS[-1], **changes)

    format_changed(change)


def headed(heading: str, unpaid: bool) -> Callable[[Site], None]:
    """Four paid bills under this heading; the oldest one may still be owed."""

    def change(site: Site) -> None:
        bills = YEARS[:4]
        site.current, site.archived = [], bills
        page = site.bills_page()
        assert "<h3>Facturi achitate</h3>" in page
        site.page = page.replace("<h3>Facturi achitate</h3>", heading)
        if unpaid:
            oldest = replace(bills[-1], rest="45.00", status="Neachitat&abreve;")
            site.details[oldest.key] = detail(oldest)

    return change


@pytest.mark.parametrize(
    "heading",
    [
        "<h3>Facturi achitate si restante</h3>",
        "<h3>Facturi achitate <span>si restante</span></h3>",
        "<h3><span>Facturi achitate</span> si restante</h3>",
        "<h3><span>Restante si</span> <span>Facturi achitate</span></h3>",
        "<div>Restante si <b>Facturi achitate</b></div>",
        "<div><b>Facturi achitate</b> si restante</div>",
        "<div>Facturi achitate si neachitate</div>",
        "<div><span>Restante si</span> <b>Facturi achitate</b></div>",
        "<h3>Restante din anii trecuti si <b>Facturi achitate</b></h3>",
        "<h3>Facturi restante din anii trecuti si <b>Facturi achitate</b></h3>",
        "<div><span>Restante si</span> <em><b>Facturi achitate</b></em></div>",
        "<div><a>Restante si</a> <b>Facturi achitate</b></div>",
        "<div><label>Restante si</label> <b>Facturi achitate</b></div>",
    ],
)
def test_a_mixed_heading_proves_nothing(heading: str) -> None:
    format_changed(headed(heading, unpaid=True))
    site, snapshot = fetched(headed(heading, unpaid=False))
    assert [bill.remaining for bill in bills_of(snapshot).values()] == [ron(0)] * 4
    assert site.calls.count(DETAIL) == 4


@pytest.mark.parametrize(
    "heading",
    [
        "<h3>Facturi achitate</h3>",
        "<h3>Facturi achitate (18)</h3>",
        "<h3>Facturi achitate: 18</h3>",
        "<h3>Istoric facturi achitate</h3>",
        "<div>Istoric <b>Facturi achitate</b> (4)</div>",
        "<h3><span>Facturi achitate</span></h3>",
        "<div><div>Contul meu si alte lucruri</div><div><h3>Facturi achitate</h3></div></div>",
    ],
)
def test_a_plain_heading_proves_what_stands_under_it(heading: str) -> None:
    site, snapshot = fetched(headed(heading, unpaid=False))
    assert snapshot.complete and site.calls.count(DETAIL) == 3


def many_paid(count: int) -> list[Bill]:
    return [Bill(f"{100 + n}", "01-01-2026") for n in range(count)]


def test_an_interrupted_history_has_to_fit_in_the_requests() -> None:
    site, snapshot = fetched(paid_history("sentence", many_paid(39)))
    assert snapshot.complete and len(site.calls) == 40
    format_changed(paid_history("sentence", many_paid(40)))
    # Uninterrupted, its length does not matter.
    site, snapshot = fetched(paid_history("bare heading", many_paid(60)))
    assert snapshot.complete and len(site.calls) == 4


def test_current_bills_are_read_first() -> None:
    site, harness = start()
    session = signed_in(harness)
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.extend(request.url.params.get_list("invoice_id"))
        return site.handle(request)

    harness.handler = handle
    fetch(harness, session)
    assert asked == [OWED.key, PAID[0].key, PAID[1].key]


@pytest.mark.parametrize("which", [0, 1, 2])
@pytest.mark.parametrize(
    "changes",
    [
        {"status": "<div>Status: <span>Neachitat&abreve;</span></div>"},
        {"status": ""},
        {"rest": "<div>Rest: <span>1.00 LEI</span></div>"},
    ],
    ids=["called unpaid", "no status", "something left"],
)
def test_the_newest_three_paid_have_to_be_paid(which: int, changes: dict[str, str]) -> None:
    paid = [*PAID, Bill("001", "01-12-2025")]

    def change(site: Site) -> None:
        site.current, site.archived = [], paid
        site.details[paid[which].key] = detail(paid[which], **changes)

    format_changed(change)


def nothing_current(replacement: str) -> Callable[[Site], None]:
    def change(site: Site) -> None:
        site.current = []
        page = site.bills_page()
        assert "<h3>Facturi achitate</h3>" in page
        site.page = page.replace("<h3>Facturi achitate</h3>", replacement)

    return change


@pytest.mark.parametrize(
    "heading",
    [
        "<h3>Facturi <b>achitate</b></h3>",
        "<h3><span>Facturi</span> <span>achitate</span></h3>",
        "<div>Istoric Facturi achitate</div>",
        "<h3>FACTURI ACHITATE (2)</h3>",
        "<h3><span>facturi achitate</span></h3>",
        "<p>Nu aveti facturi curente</p><h3>Facturi achitate</h3>",
        "<p>Facturi curente apar aici in trei zile de la emitere.</p><h3>Facturi achitate</h3>",
        "<p>Nu aveti <b>facturi curente</b></p><h3>Facturi achitate</h3>",
    ],
)
def test_headings_that_are_understood(heading: str) -> None:
    assert [bill.remaining for bill in bills_of(read(nothing_current(heading))).values()] == [
        ron(0),
        ron(0),
    ]


@pytest.mark.parametrize(
    "heading",
    [
        "<h3>Facturi <b>curente</b></h3><h3>Facturi achitate</h3>",
        "<div>Facturi curente (1)</div><h3>Facturi achitate</h3>",
        "<p>Facturile dvs. facturi achitate apar mai jos, dupa procesare.</p>",
    ],
    ids=["split", "with a count", "only a sentence"],
)
def test_headings_without_their_rows(heading: str) -> None:
    format_changed(nothing_current(heading))


def confirming(response: httpx.Response) -> Callable[[], Session]:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001",)))
    harness.handler = lambda request: (
        response if request.url.path.endswith("confirm-existing") else site.handle(request)
    )
    return lambda: signed_in(harness)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"location": "/"}),
        httpx.Response(200, json={"success": True}),
        httpx.Response(200, json={}),
        httpx.Response(200),
        httpx.Response(200, html=CHANGED),
    ],
    ids=["moved", "json", "empty json", "empty", "page of the site"],
)
def test_an_address_that_is_confirmed(response: httpx.Response) -> None:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001",)))
    cookie = {"set-cookie": "DGSESS=invented-9999; Path=/; Secure"}
    harness.handler = lambda request: (
        httpx.Response(
            response.status_code, headers={**response.headers, **cookie}, content=response.content
        )
        if request.url.path.endswith("confirm-existing")
        else site.handle(request)
    )
    assert signed_in(harness)["cookies"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(200, html=MAINTENANCE), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, html=document("<p>Nou</p>")), ErrorCategory.FORMAT_CHANGED),
        (httpx.Response(200, text="OK"), ErrorCategory.FORMAT_CHANGED),
        (
            httpx.Response(200, html=document('<a href="/auth/logout">x</a><input type="radio">')),
            ErrorCategory.FORMAT_CHANGED,
        ),
    ],
    ids=["maintenance", "changed", "text", "radios"],
)
def test_an_address_that_is_not_confirmed(
    response: httpx.Response, expected: ErrorCategory
) -> None:
    assert refused(confirming(response)) is expected


def test_a_code_asked_for_after_the_address_was_confirmed() -> None:
    site, harness = start(lambda s: setattr(s, "addresses", ("71001",)))
    harness.handler = lambda request: (
        httpx.Response(302, headers={"location": "/auth/2fa"})
        if request.url.path.endswith("confirm-existing")
        else site.handle(request)
    )
    with pytest.raises(SessionExpired):
        signed_in(harness)


def address_select(body: str) -> tuple[Site, Harness]:
    site, harness = start()
    page = document('<a href="/auth/logout">x</a>' + body)
    harness.handler = lambda request: (
        httpx.Response(200, html=page)
        if "address-select" in request.url.path
        else site.handle(request)
    )
    return site, harness


def test_addresses_named_only_by_their_labels() -> None:
    _, harness = address_select(
        '<form><input type="radio" name="loc" id="a" value="7"><label for="a">S1</label></form>'
    )
    question = reply(harness, reply(harness, log_in(harness), "0"), CODE)
    assert isinstance(question, Challenge) and [label for _, label in question.options] == ["S1"]


@pytest.mark.parametrize(
    "radios",
    [
        '<input type="radio" name="loc" value="7">',
        '<input type="radio" name="address">',
    ],
    ids=["no label", "no value"],
)
def test_radios_that_are_not_understood(radios: str) -> None:
    _, harness = address_select(f"<form>{radios}</form>")
    assert refused(lambda: signed_in(harness)) is ErrorCategory.FORMAT_CHANGED


def sending(response: httpx.Response) -> tuple[Harness, Challenge]:
    _, harness = start()
    channel = log_in(harness)
    assert isinstance(channel, Challenge)
    harness.requests.clear()
    harness.handler = lambda request: response
    return harness, channel


CODE_FIELD = document('<form><input name="code"></form>')


@pytest.mark.parametrize(
    "page",
    [
        MAINTENANCE,
        CHANGED.replace("my-account", "other"),
        CHANGED,
        document('<form><input type="hidden" name="code"></form>'),
        "<html><p>Nou</p></html>",
    ],
    ids=["maintenance", "changed", "of the site", "hidden field", "html only"],
)
def test_a_page_that_is_no_proof_of_a_code(page: str) -> None:
    harness, channel = sending(httpx.Response(200, html=page))
    assert refused(lambda: reply(harness, channel, "0")) is ErrorCategory.FORMAT_CHANGED
    assert len(harness.requests) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, html="OK"),
        httpx.Response(200, text="OK"),
        httpx.Response(200),
        httpx.Response(200, html="<div><p>Trimis</p></div>"),
        httpx.Response(200, html="<script>location='/auth/2fa'</script>"),
        httpx.Response(200, html="<script>grecaptcha.reset()</script>"),
        httpx.Response(200, html=CODE_FIELD),
        httpx.Response(200, html=document('<input autocomplete="one-time-code">')),
        httpx.Response(200, html=code_page()),
    ],
    ids=[
        "text",
        "plain",
        "empty",
        "fragment",
        "script",
        "captcha in script",
        "field",
        "one time",
        "code page",
    ],
)
def test_an_answer_after_which_the_code_is_asked_for(response: httpx.Response) -> None:
    harness, channel = sending(response)
    assert isinstance(reply(harness, channel, "0"), Challenge)


@pytest.mark.parametrize(
    "attribute",
    [
        'name="sms-pin"',
        'name="otp"',
        'id="input_2fa"',
        'name="user[pin]"',
        'name="verificationCode"',
        'name="smsPin"',
        'name="otpInput"',
        'id="OTPInput"',
        'name="api-post-2fa-code"',
        'id="apiPost2faPin"',
    ],
)
def test_other_names_of_the_code_field(attribute: str) -> None:
    harness, channel = sending(httpx.Response(200, html=document(f"<input {attribute}>")))
    assert isinstance(reply(harness, channel, "0"), Challenge)


@pytest.mark.parametrize(
    "attribute",
    [
        'name="cod_postal"',
        'name="codPostal"',
        'name="postCode"',
        'id="post_code"',
        'id="postal-code"',
        'name="zipcode"',
        'name="shipping"',
        'name="option"',
    ],
)
def test_fields_that_are_not_for_the_code(attribute: str) -> None:
    harness, channel = sending(httpx.Response(200, html=document(f"<input {attribute}>")))
    assert refused(lambda: reply(harness, channel, "0")) is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, html=document('<input name="code">' + ASKED)),
        httpx.Response(200, html="<div class='g-recaptcha'></div>"),
        httpx.Response(200, text="<div class='g-recaptcha'></div>"),
        httpx.Response(200, html="Captcha invalid"),
    ],
    ids=["page", "fragment", "unlabelled", "words"],
)
def test_a_captcha_instead_of_a_code(response: httpx.Response) -> None:
    harness, channel = sending(response)
    assert refused(lambda: reply(harness, channel, "0")) is ErrorCategory.BLOCKED


def test_a_refusal_to_send_a_code() -> None:
    harness, channel = sending(httpx.Response(401))
    with pytest.raises(SessionExpired):
        reply(harness, channel, "0")


@pytest.mark.parametrize(
    ("written", "minor"), [("1,234.50", 123450), ("12,345,678.00", 1234567800)]
)
def test_thousands(written: str, minor: int) -> None:
    bill = replace(OWED, amount=written, rest=written)
    found = bills_of(read(lambda s: setattr(s, "current", [bill])))["90004"]
    assert (found.total, found.remaining) == (ron(minor), ron(minor))


@pytest.mark.parametrize(
    "written", ["1,23.40", "1,23.4", "1.234,50", "12,34.00", "0,123.00", "1,234", "1234"]
)
def test_thousands_that_could_be_misread(written: str) -> None:
    format_changed(lambda s: setattr(s, "current", [replace(OWED, amount=written)]))


@pytest.mark.parametrize("key", ["detail.captcha", "detail.wrong_code"])
def test_the_texts_name_no_provider(key: str) -> None:
    for language in ("en", "ro"):
        assert "Digi" not in load_texts(language)[key]


# --- sessions ---


def test_cookies_are_saved_as_they_are_renewed() -> None:
    site, harness = start()
    session = signed_in(harness)
    before = session["cookies"][0]["value"]
    harness.saved.clear()
    fetch(harness, session)
    made_so_far = len(harness.requests)
    assert [made for made, _ in harness.saved] == [made_so_far - n for n in (3, 2, 1, 0)]
    latest = harness.saved[-1][1]["cookies"][0]["value"]
    assert latest == f"invented-{site.renewals:04}" != before


@pytest.mark.parametrize(
    "session",
    [
        {},
        {"cookies": []},
        {"cookies": "DGSESS"},
        {"cookies": [{"name": "DGSESS"}]},
        {
            "cookies": [
                {"name": "a", "value": "b", "domain": "www.digi.ro", "path": "/", "expiry": 1}
            ]
        },
    ],
)
def test_an_unusable_session_sends_nothing(session: Session) -> None:
    _, harness = start()
    with pytest.raises(SessionExpired):
        fetch(harness, session)
    assert not harness.requests


@pytest.mark.parametrize(
    "location", ["/auth/login", "/auth/2fa", "/auth/address-select", "/auth/login?next=1"]
)
@pytest.mark.parametrize("step", ["/my-account/invoices", "/my-account/invoices/details"])
def test_a_redirect_to_sign_in_ends_the_fetch(step: str, location: str) -> None:
    site, harness = start()
    session = signed_in(harness)
    harness.saved.clear()
    harness.requests.clear()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == step:
            return httpx.Response(302, headers={"location": location, "set-cookie": "DGSESS=out"})
        return site.handle(request)

    harness.handler = handle
    with pytest.raises(SessionExpired):
        fetch(harness, session)
    assert harness.requests[-1].url.path == step
    assert all("out" not in json.dumps(saved) for _, saved in harness.saved)


@pytest.mark.parametrize(
    "response", [httpx.Response(200, html=login_page()), httpx.Response(401)], ids=["page", "401"]
)
def test_a_page_that_asks_to_sign_in_ends_the_fetch(response: httpx.Response) -> None:
    _, harness = start()
    session = signed_in(harness)
    harness.handler = lambda request: response
    with pytest.raises(SessionExpired):
        fetch(harness, session)


@pytest.mark.parametrize(
    "location", ["/my-account/profile", "https://pay.invalid/", "/plata", "http://[x"]
)
def test_a_redirect_elsewhere_is_not_followed(location: str) -> None:
    _, harness = start()
    session = signed_in(harness)
    harness.requests.clear()
    harness.handler = lambda request: httpx.Response(302, headers={"location": location})
    assert refused(lambda: fetch(harness, session)) is ErrorCategory.FORMAT_CHANGED
    assert len(harness.requests) == 1


def test_a_redirect_within_the_list_is_followed() -> None:
    site, harness = start()
    session = signed_in(harness)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/my-account/invoices" and not request.url.query:
            return httpx.Response(302, headers={"location": "/my-account/invoices?page=1"})
        return site.handle(request)

    harness.handler = handle
    assert fetch(harness, session).complete


# --- through the application ---


def test_an_ended_session_waits_for_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site()

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        return site.handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    with open_site(tmp_path, providers=("digi",)) as app:
        household = app.repo.add_household("Home")
        account = app.repo.add_account(household.id, "digi", "Digi").id
        session = signed_in(Harness(DigiConnector(), site.handle))
        app.services.vault.store(account, "session", session)
        check = app.services.runner.check
        assert app.run(check(account)) is RunOutcome.OK
        bills = app.repo.list_bills(account)
        site.calls.clear()
        site.expired = True
        assert app.run(check(account)) is RunOutcome.FAILED
        [stored] = app.repo.list_accounts()
        assert stored.state is AccountState.ACTION_REQUIRED
        assert app.repo.list_bills(account) == bills and len(bills) == 3
        # One request, which was turned away; no sign-in and no code.
        assert site.calls == [INVOICES]


@pytest.fixture(autouse=True)
def _no_leftover_handlers() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers, root.level = handlers, level


# --- hostile or unusual pages ---


def due_of(text: str) -> date | None:
    """The due date read from a current row whose description has this in its span."""
    page = parse(Site().bills_page().replace(f"<span>{OWED.due}</span>", f"<span>{text}</span>"))
    return read_bills(page).current[0].due


@pytest.mark.parametrize(
    ("text", "due"),
    [
        ("25-03-2026", date(2026, 3, 25)),
        ("Scadenta: 25-03-2026", date(2026, 3, 25)),
        ("data SCADEN\u021aEI 25-03-2026", date(2026, 3, 25)),
        ("Emisa 25-03-2026", None),
        ("scadenta", None),
        ("", None),
    ],
)
def test_the_due_date_and_what_stands_before_it(text: str, due: date | None) -> None:
    assert due_of(text) == due


def test_a_long_due_text_is_read_quickly() -> None:
    # Took half a minute at this size, and grew with its square.
    began = time.monotonic()
    assert due_of("scaden" * 20_000) is None
    assert time.monotonic() - began < 10


def huge_amount(site: Site) -> None:
    site.current = [replace(OWED, amount="9" * 5000 + ".00")]


def huge_reference(site: Site) -> None:
    site.page = site.bills_page().replace("Toate adresele", "&#" + "1" * 5000 + ";")


@pytest.mark.parametrize("change", [huge_amount, huge_reference])
def test_an_overlong_number_is_an_unreadable_answer(change: Callable[[Site], None]) -> None:
    format_changed(change)


# --- the application keeps answering ---


def watched(
    monkeypatch: pytest.MonkeyPatch, name: str, seen: list[str], *, slow: float = 0
) -> None:
    """Note each call of a function of the connector that is made on the event loop."""
    real = getattr(digi, name)

    def watching(*args: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            seen.append(name)
        time.sleep(slow)
        return real(*args)

    monkeypatch.setattr(digi, name, watching)


def test_pages_are_not_parsed_or_read_on_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    for name in ("parse", "read_bills", "read_details"):
        watched(monkeypatch, name, seen)
    site, harness = start()
    fetch(harness, signed_in(harness))
    assert DETAIL in site.calls and seen == []


def test_other_work_goes_on_while_a_page_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    site, harness = start()
    session = signed_in(harness)
    watched(monkeypatch, "parse", [], slow=0.2)

    async def meanwhile(ctx: Context) -> int:
        work = asyncio.create_task(harness.connector.fetch(ctx, session))
        looks = 0
        while not work.done():
            await asyncio.sleep(0.02)
            looks += 1
        await work
        return looks

    # At least 4 pages of 0.2 seconds each: the loop looks far more often than once a page.
    assert harness.run(meanwhile) > 15


def test_a_time_limit_ends_the_wait_for_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    site, harness = start()
    session = signed_in(harness)
    watched(monkeypatch, "parse", [], slow=1)

    async def limited(ctx: Context) -> None:
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                await harness.connector.fetch(ctx, session)
        assert time.monotonic() - began < 0.9

    harness.run(limited)


# --- cookies ---


class Cookies(Site):
    """A Digi that sets further cookies with its list of bills."""

    def __init__(self, extra: list[bytes]) -> None:
        super().__init__()
        self.extra = extra
        self.received: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.received.append(request.headers.get("cookie", ""))
        response = super().handle(request)
        if f"{request.method} {request.url.path}" == INVOICES:
            own = [
                (b"set-cookie", value.encode()) for value in response.headers.get_list("set-cookie")
            ]
            added = [(b"set-cookie", value + b"; Path=/; Max-Age=7776000") for value in self.extra]
            return httpx.Response(200, headers=own + added, content=response.content)
        return response


def checked_with(
    extra: list[bytes], session: Session | None = None
) -> tuple[list[Session], Harness]:
    """Two checks, each with what the one before saved; the saved sessions."""
    site = Cookies(extra)
    harness = Harness(DigiConnector(), site.handle)
    session = session or signed_in(harness)
    saved: list[Session] = []

    async def check(ctx: Context) -> Snapshot:
        ctx.save_session = saved.append
        return await harness.connector.fetch(ctx, saved[-1] if saved else session)

    for _ in range(2):
        assert harness.run(check).complete
    return saved, harness


def names(session: Session) -> set[str]:
    return {cookie["name"] for cookie in session["cookies"]}


@pytest.mark.parametrize(
    "cookie",
    [b"k=\xc3\xa9", b"\xc3\xa9=1", b"k=a\x01b"],
    ids=["value", "name", "control character"],
)
def test_a_cookie_that_cannot_be_sent_back_is_not_kept(cookie: bytes) -> None:
    saved, _ = checked_with([cookie])
    assert names(saved[-1]) == {"DGSESS"}


def test_a_stored_cookie_that_cannot_be_sent_does_not_stop_the_account() -> None:
    harness = Harness(DigiConnector(), Site().handle)
    session = signed_in(harness)
    bad = session["cookies"][0] | {"name": "k", "value": "\u00e9"}
    saved, _ = checked_with([], {"cookies": [*session["cookies"], bad]})
    assert names(saved[-1]) == {"DGSESS"}


def test_the_number_of_kept_cookies_is_limited() -> None:
    # Their names sort before the one of the session, which is kept all the same.
    saved, _ = checked_with([f"A{number:03}=1".encode() for number in range(90)])
    for session in saved:
        assert len(session["cookies"]) == 50 and "DGSESS" in names(session)


def test_the_size_of_kept_cookies_is_limited() -> None:
    saved, _ = checked_with([f"A{number:03}=".encode() + b"x" * 3000 for number in range(20)])
    for session in saved:
        size = sum(len(c["name"]) + len(c["value"]) for c in session["cookies"])
        assert size <= 16 * 1024 and "DGSESS" in names(session)
