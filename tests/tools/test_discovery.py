"""Full runs of the scripts against fictional answers. Nothing here reaches a network."""

import asyncio
import base64
import contextlib
import getpass
import io
import json
import re
import signal
import subprocess
import sys
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import common
import digi
import engie
import httpx
import ppc
import pytest
import vodafone
from common import Outcome, Provider, amount, run
from shape import page_name

EMAIL = "ioana.stefanescu@example.com"
LOGIN_WORD = 'Parola"mea\\Șecretă7'
ACCESS = "eyJhbGciOiJ.fictional.access"
ACCESS_2 = "eyJhbGciOiJ.fictional.second"
REFRESH = "v1.fictional-refresh-token"
REFRESH_2 = "v1.another-refresh-token"

# None of these may reach the file or the terminal.
PERSONAL = [
    EMAIL, "ioana.stefanescu", LOGIN_WORD, "Parola", ACCESS, ACCESS_2, REFRESH, REFRESH_2,
    "Ștefănescu", "Ioana", "Țăranu", "Strada Înfrățirii", "Înfrățirii", "București", "Ilfov",
    "RO49AAAA1B31007593840000", "0721000111", "+40721000111", "alt.contact@example.org",
    "ENELID-77", "5001234567", "5007654321", "CL-900100", "RO001E100200300",
    "168,80", "1.147,78", "168.80", "1147.78", "22.24",
    "15.01.2026", "2026-01-15", "31.12.2025", "2025-12-31", "INV700800", "700801", "PPCB55",
]  # fmt: skip

Handler = Callable[[httpx.Request], httpx.Response]
IMPERVA = (
    '<html><head><META NAME="robots" CONTENT="noindex"></head><body>'
    '<iframe src="/_Incapsula_Resource?x=1">Request unsuccessful. Incapsula incident ID: '
    "1234-5678</iframe></body></html>"
)


def html(text: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, html=text)


class Result:
    def __init__(
        self, code: int, text: str | None, terminal: str, waits: list[float], path: Path | None
    ) -> None:
        self.path = path
        self.code = code
        self.text = text
        self.terminal = terminal
        self.waits = waits

    @property
    def report(self) -> Any:
        assert self.text is not None
        return json.loads(self.text)


@pytest.fixture
def start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> Callable[[Provider[Any], Handler], Result]:
    monkeypatch.setattr("builtins.input", lambda prompt="": EMAIL)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": LOGIN_WORD)

    def go(provider: Provider[Any], handler: Handler) -> Result:
        waits: list[float] = []

        async def pause(seconds: float) -> None:
            waits.append(seconds)

        folder = tmp_path / "out"
        code = run(provider, transport=httpx.MockTransport(handler), pause=pause, folder=folder)
        files = list(folder.glob("*")) if folder.exists() else []
        assert len(files) <= 1
        path = files[0] if files else None
        text = files[0].read_text("utf-8") if files else None
        if files:
            assert re.fullmatch(rf"{provider.id}-\d{{4}}-\d\d-\d\d\.json", files[0].name)
        out, err = capfd.readouterr()
        assert err == ""
        return Result(code, text, out, waits, path)

    return go


Start = Callable[[Provider[Any], Handler], Result]


def assert_private(result: Result) -> None:
    for place in (result.text or "", json.dumps(result.text), result.terminal):
        for value in PERSONAL:
            assert value.casefold() not in place.casefold()


# --- PPC ---


def soap(method: str, body: str, status: int = 200) -> httpx.Response:
    text = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" xmlns:n="urn:x">'
        f"<s:Body><n:{method}Response>{body}</n:{method}Response></s:Body></s:Envelope>"
    )
    return httpx.Response(
        status, content=text.encode(), headers={"content-type": "text/xml; charset=utf-8"}
    )


FAULT = (
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
    "<faultcode>s:Client</faultcode><faultstring>Utilizator ioana.stefanescu@example.com"
    "</faultstring></s:Fault></s:Body></s:Envelope>"
)


def ppc_location(number: str) -> str:
    return (
        f"<Row><clientCode>CL-900100</clientCode><paymentCode>5001234567</paymentCode>"
        f"<supplyType>GAZ</supplyType><consumptionLocations><Row>"
        f"<idConsumptionLocation>{number}</idConsumptionLocation><pod>RO001E100200300</pod>"
        "<address>Strada Înfrățirii 7, București</address>"
        "</Row></consumptionLocations></Row>"
    )


class Ppc:
    def __init__(self, **answers: httpx.Response) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self.requests: list[httpx.Request] = []

    def body(self, method: str) -> str:
        return {
            "GetToken": (
                f"<Rows><Row><access_token>{ACCESS}</access_token><token_type>Bearer</token_type>"
                "<expires_in>3600</expires_in><enelid>ENELID-77</enelid></Row></Rows>"
            ),
            "ConsumptionLocationsAssociatedV2": f"<Rows>{ppc_location('5007654321')}</Rows>",
            "OnlinePaymentsListV2": (
                "<Rows><Row><clientName>Ștefănescu Ioana</clientName><documentList>"
                "<Row><documentId>INV700800</documentId><status>Neachitată</status>"
                "<balance>1.147,78</balance><iban>RO49AAAA1B31007593840000</iban></Row>"
                "</documentList></Row></Rows>"
            ),
            "InvoicesListV4": (
                "<Rows><Row><idInvoiceBill>INV700800</idInvoiceBill><bill>PPCB55</bill>"
                "<amount>1147.78</amount><date>31.12.2025</date><maturity>15.01.2026</maturity>"
                "</Row><Row><idInvoiceBill>INV700801</idInvoiceBill><bill>PPCB56</bill>"
                "<amount>168,80</amount><date>2025-12-31</date></Row></Rows>"
            ),
            "PaymentsList": (
                "<Rows><Row><total>168.80</total><date>31.12.2025</date>"
                "<payer>Țăranu, 0721000111</payer></Row></Rows>"
            ),
        }[method]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "myppc.ppcenergy.ro"
        method = request.headers["SOAPAction"].strip('"')
        self.seen.append(method)
        self.requests.append(request)
        assert f"<urn:{method}Request>".encode() in request.content
        return self.answers.get(method) or soap(method, self.body(method))


def test_ppc_full_run(start: Start) -> None:
    server = Ppc()
    result = start(ppc.PROVIDER, server)
    assert result.code == 0
    assert_private(result)
    assert server.seen == [
        "GetToken",
        "ConsumptionLocationsAssociatedV2",
        "OnlinePaymentsListV2",
        "InvoicesListV4",
        "PaymentsList",
    ]
    assert result.waits == [1.0] * 4
    assert ACCESS.encode() not in server.requests[0].content
    assert all(ACCESS.encode() in r.content for r in server.requests[1:])
    report = result.report
    assert report["result"] == Outcome.OK
    assert report["facts"] == {
        "complete": True,
        "locations": 1,
        "locations_checked": 1,
        "bills": 2,
        "bills_per_location": [2],
        "outstanding_documents": 1,
        "outstanding_matching_a_bill_by_id": 1,
        "outstanding_matching_a_bill_by_number": 0,
        "status_texts": ["Neachitată"],
        "all_matched_balances_equal_totals": True,
        "matched_balances_equal": 1,
        "matched_balances_different": 0,
        "matched_balances_unclear": 0,
        "payments_matched_by": "amount",
        "listed_bills_with_payment": 0,
        "listed_bills_without_payment": 1,
        "unlisted_bills_with_payment": 1,
        "unlisted_bills_without_payment": 0,
        "listed_bills_with_zero_balance": 0,
    }
    row = report["shapes"]["InvoicesListV4"]["shape"]["Rows"]["Row"]
    assert row["<list>"] == 2
    assert row["<items>"]["maturity"] == ["<missing>", "str:date(dd.mm.yyyy)"]
    assert "look through" in result.terminal


def test_ppc_different_balance_and_failed_outstanding_list(start: Start) -> None:
    documents = (
        "<Rows><Row><documentList><Row><documentId>INV700800</documentId><status>cod 700801"
        "</status><balance>22.24</balance></Row></documentList></Row></Rows>"
    )
    result = start(ppc.PROVIDER, Ppc(OnlinePaymentsListV2=soap("X", documents)))
    facts = result.report["facts"]
    assert facts["all_matched_balances_equal_totals"] is False
    assert facts["status_texts"] == ["str:unrecognised-status"]
    assert_private(result)


def test_ppc_facts_are_unknown_when_a_call_failed(start: Start) -> None:
    fault = httpx.Response(500, content=FAULT, headers={"content-type": "text/xml"})
    result = start(ppc.PROVIDER, Ppc(OnlinePaymentsListV2=fault))
    assert_private(result)
    facts = result.report["facts"]
    assert facts["complete"] is False
    assert facts["bills"] == 2
    assert facts["outstanding_documents"] is None
    assert facts["unlisted_bills_with_payment"] is None


def test_ppc_counts_bills_by_list_and_payment(start: Start) -> None:
    bills = "".join(
        f"<Row><idInvoiceBill>INV{n}</idInvoiceBill><amount>10,00</amount></Row>"
        for n in (700801, 700802, 700803, 700804)
    )
    documents = (
        "<Rows><Row><documentList><Row><documentId>INV700801</documentId><balance>0,00</balance>"
        "</Row><Row><documentId>INV700802</documentId><balance>10,00</balance></Row>"
        "</documentList></Row></Rows>"
    )
    payments = "".join(
        f"<Row><document>INV{n}</document><total>10,00</total></Row>" for n in (700801, 700803)
    )
    server = Ppc(
        InvoicesListV4=soap("X", f"<Rows>{bills}</Rows>"),
        OnlinePaymentsListV2=soap("X", documents),
        PaymentsList=soap("X", f"<Rows>{payments}</Rows>"),
    )
    result = start(ppc.PROVIDER, server)
    assert_private(result)
    facts = result.report["facts"]
    assert facts["payments_matched_by"] == "reference"
    assert facts["listed_bills_with_payment"] == 1
    assert facts["listed_bills_without_payment"] == 1
    assert facts["unlisted_bills_with_payment"] == 1
    assert facts["unlisted_bills_without_payment"] == 1
    assert facts["listed_bills_with_zero_balance"] == 1


def test_ppc_one_payment_matches_one_bill_by_amount(start: Start) -> None:
    row = "<Row><idInvoiceBill>INV70080{}</idInvoiceBill><amount>168,80</amount></Row>"
    bills = soap("X", f"<Rows>{row.format(1)}{row.format(2)}</Rows>")
    facts = start(ppc.PROVIDER, Ppc(InvoicesListV4=bills)).report["facts"]
    assert facts["payments_matched_by"] == "amount"
    assert facts["unlisted_bills_with_payment"] == 1
    assert facts["unlisted_bills_without_payment"] == 1


def test_ppc_answer_without_rows_has_no_bills(start: Start) -> None:
    answer = soap("X", "<textReturn>Nicio factura</textReturn><code>7</code>")
    facts = start(ppc.PROVIDER, Ppc(InvoicesListV4=answer)).report["facts"]
    assert facts["bills_per_location"] == [0]


def test_ppc_nested_status_does_not_break_the_run(start: Start) -> None:
    documents = (
        "<Rows><Row><documentList><Row><documentId>INV700800</documentId>"
        "<status><code>7</code></status></Row><Row><documentId>INV700801</documentId>"
        "<status>a</status><status>b</status></Row></documentList></Row></Rows>"
    )
    result = start(ppc.PROVIDER, Ppc(OnlinePaymentsListV2=soap("X", documents)))
    assert result.code == 0
    assert result.report["facts"]["status_texts"] == []


def test_ppc_does_not_show_status_codes(start: Start) -> None:
    documents = (
        "<Rows><Row><documentList><Row><documentId>INV700800</documentId><status>5</status>"
        "</Row></documentList></Row></Rows>"
    )
    result = start(ppc.PROVIDER, Ppc(OnlinePaymentsListV2=soap("X", documents)))
    assert result.report["facts"]["status_texts"] == ["str:digits"]


def test_ppc_stops_when_forbidden_but_keeps_what_it_has(start: Start) -> None:
    server = Ppc(PaymentsList=httpx.Response(403, content=b""))
    server.answers["ConsumptionLocationsAssociatedV2"] = soap(
        "X", f"<Rows>{ppc_location('5007654321')}{ppc_location('5007654322')}</Rows>"
    )
    result = start(ppc.PROVIDER, server)
    assert server.seen[-1] == "PaymentsList"
    assert server.seen.count("InvoicesListV4") == 1
    assert (result.code, result.report["result"]) == (1, Outcome.REFUSED)
    facts = result.report["facts"]
    assert facts["complete"] is False
    assert facts["bills_per_location"] == [2]
    assert facts["listed_bills_with_payment"] is None


def test_ppc_checks_at_most_five_locations(start: Start) -> None:
    rows = "".join(ppc_location(f"50000000{n}") for n in range(8))
    server = Ppc(ConsumptionLocationsAssociatedV2=soap("X", f"<Rows>{rows}</Rows>"))
    facts = start(ppc.PROVIDER, server).report["facts"]
    assert (facts["locations"], facts["locations_checked"]) == (8, 5)
    assert server.seen.count("InvoicesListV4") == server.seen.count("PaymentsList") == 5


def test_ppc_entity_expansion_is_not_followed(start: Start) -> None:
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><x>&b;</x>'
    answer = httpx.Response(200, content=bomb, headers={"content-type": "text/xml"})
    result = start(ppc.PROVIDER, Ppc(GetToken=answer))
    assert result.report["result"] == Outcome.NOT_UNDERSTOOD


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401),
        httpx.Response(403, json={"message": EMAIL}),
        httpx.Response(200, content=FAULT, headers={"content-type": "text/xml"}),
        httpx.Response(500, content=FAULT, headers={"content-type": "text/xml"}),
        soap("GetToken", "<Rows/>"),
    ],
)
def test_ppc_login_refused(start: Start, answer: httpx.Response) -> None:
    server = Ppc(GetToken=answer)
    result = start(ppc.PROVIDER, server)
    assert server.seen == ["GetToken"]
    assert result.code == 1
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert result.report["facts"] is None
    assert "refused the login" in result.terminal
    assert_private(result)


# --- Engie ---


class Engie:
    json_status = 200

    def __init__(self, **answers: httpx.Response) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self.requests: list[httpx.Request] = []
        self.data: dict[str, Any] = {
            "/myservices/v1/login": {
                "error": False,
                "data": {"token": ACCESS, "refresh_token": REFRESH, "exp": 7200},
            },
            "/oauth/token": {"access_token": ACCESS_2, "refresh_token": REFRESH_2},
            "/myservices/v1/placesofconsumption": {
                "data": {
                    "places_of_consumption": [
                        {
                            "poc_number": "5007654321",
                            "pa": "CL-900100",
                            "partner_name": "Ștefănescu Ioana",
                            "phone": "+40721000111",
                            "address": {"street": "Strada Înfrățirii", "county": "Ilfov"},
                            "cont_contract": [{"contract_account_number": "5001234567"}],
                        }
                    ]
                }
            },
            "/myservices/v1/placesofconsumption/divisions/5007654321": {
                "data": {
                    "divisions": [
                        {"division": "gaz", "installation_number": 700801},
                        {"division": "electricitate", "pod": "RO001E100200300"},
                    ],
                }
            },
            "/myservices/v1/contracts": {
                "data": [{"holder": "Țăranu", "email": "alt.contact@example.org"}]
            },
            "/myservices/v1/widgets/ballance": {"data": {"total": "1.147,78 lei"}},
            "/myservices/v1/invoices/ballance-details": {
                "data": {
                    "total": "1.147,78 lei",
                    "details": [
                        {
                            "contract_account": "5001234567",
                            "gaz": 1147.78,
                            "electricitate": 0.0,
                            "total": 1147.78,
                        }
                    ],
                }
            },
            "/myservices/v1/invoices/history-only/5007654321": {
                "data": [
                    {
                        "invoice_number": "INV700800",
                        "status": "neachitata",
                        "total": "1.147,78 lei",
                        "rest_de_plata": "1147,78",
                        "due_date": "15.01.2026",
                        "5001234567": "Ioana",
                    },
                    {
                        "invoice_number": "INV700801",
                        "status": "achitata",
                        "total": 168.80,
                        "rest_de_plata": 0,
                        "due_date": "2025-12-31",
                    },
                ]
            },
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        host = "auth.engie.ro" if path == "/oauth/token" else "gwss.engie.ro"
        assert request.url.host == host
        self.seen.append(path)
        self.requests.append(request)
        name = path.removeprefix("/myservices/v1/").split("/5")[0]
        is_json = request.headers.get("content-type") == "application/json"
        if path == DETAILS and is_json and self.json_status != 200:
            return httpx.Response(self.json_status, json={"message": "Ioana"})
        if name in self.answers:
            return self.answers[name]
        return httpx.Response(200, json=self.data[path])


BASE = "/myservices/v1"
PLACES = f"{BASE}/placesofconsumption"
DIVISIONS = f"{PLACES}/divisions/5007654321"
HISTORY = f"{BASE}/invoices/history-only/5007654321"
WIDGET = f"{BASE}/widgets/ballance"
DETAILS = f"{BASE}/invoices/ballance-details"
CONTRACTS = f"{BASE}/contracts"
NO_BILLS: dict[str, Any] = {
    "remaining_zero": 0,
    "remaining_positive": 0,
    "remaining_negative": 0,
    "missing": 0,
}


def test_engie_full_run(start: Start) -> None:
    server = Engie()
    result = start(engie.PROVIDER, server)
    assert result.code == 0
    assert_private(result)
    assert server.seen == [
        *(f"{BASE}/login", PLACES, DIVISIONS, HISTORY, WIDGET, DETAILS, CONTRACTS),
        *("/oauth/token", PLACES),
    ]
    assert result.waits == [1.0] * 8
    login = parse_qs(server.requests[0].content.decode())
    assert login == {"username": [EMAIL], "password": [LOGIN_WORD]}
    for request in server.requests[1:7]:
        assert request.headers["authorization"] == f"Bearer {ACCESS}"
    assert server.requests[8].headers["authorization"] == f"Bearer {ACCESS_2}"
    widget, details = server.requests[4:6]
    assert (widget.method, details.method) == ("POST", "POST")
    assert widget.headers["content-type"].startswith("multipart/form-data")
    assert b'name="contract_account[]"' in widget.content
    assert b"5001234567" in widget.content
    assert json.loads(details.content) == {"contract_account": ["5001234567"]}
    params = server.requests[3].url.params
    assert params["pa"] == "CL-900100"
    assert params["startDate"] < params["endDate"]
    assert result.report["facts"] == {
        "complete": True,
        "token_refresh_worked": True,
        "refresh_returned_new_refresh_token": True,
        "read_with_new_token_worked": True,
        "locations": 1,
        "locations_checked": 1,
        "divisions": 2,
        "divisions_per_location": [2],
        "contract_accounts_found": 1,
        "contract_accounts_per_location": [1],
        "gas_and_electricity_share_contract_account": "yes",
        "bills": 2,
        "bills_per_location": [2],
        "bills_listed_more_than_once": 0,
        "status_like_fields": ["status"],
        "remaining_like_fields": ["rest_de_plata"],
        "due_date_like_fields": ["due_date"],
        "total_like_fields": ["total"],
        "status_values": {"status": ["achitata", "neachitata"]},
        "paid_looking_bills": NO_BILLS | {"remaining_zero": 1},
        "unpaid_looking_bills": NO_BILLS | {"remaining_positive": 1},
        "unrecognised_bills": NO_BILLS,
        "widget_balance": {
            "sign": "positive",
            "equals_unpaid_bills": True,
            "rows": 0,
            "rows_with_gas_and_electricity": 0,
        },
        "details_balance": {
            "sign": "positive",
            "equals_unpaid_bills": True,
            "rows": 1,
            "rows_with_gas_and_electricity": 0,
        },
        "balance_totals_agree": True,
    }


@pytest.mark.parametrize("status", [400, 415, 422])
def test_engie_balance_form_after_a_rejected_json(start: Start, status: int) -> None:
    server = Engie()
    server.json_status = status
    result = start(engie.PROVIDER, server)
    assert_private(result)
    assert server.seen.count(DETAILS) == 2
    form = server.requests[6]
    assert form.headers["content-type"].startswith("multipart/form-data")
    assert result.report["facts"]["details_balance"]["sign"] == "positive"


@pytest.mark.parametrize("status", [404, 500])
def test_engie_no_balance_form_after_other_errors(start: Start, status: int) -> None:
    server = Engie()
    server.json_status = status
    facts = start(engie.PROVIDER, server).report["facts"]
    assert server.seen.count(DETAILS) == 1
    assert facts["details_balance"] is None
    assert facts["balance_totals_agree"] is None


def test_engie_balance_sign_rows_and_disagreement(start: Start) -> None:
    server = Engie()
    server.data[WIDGET] = {"data": {"total": "-22,24 lei"}}
    server.data[DETAILS] = {
        "data": {
            "total": 0,
            "details": [
                {"gaz": "10,00", "electricitate": "5,00"},
                {"gaz": 1, "electricitate": 0},
                {"gaz": 1},
            ],
        }
    }
    facts = start(engie.PROVIDER, server).report["facts"]
    assert facts["widget_balance"]["sign"] == "negative"
    assert facts["details_balance"]["sign"] == "zero"
    assert facts["details_balance"]["rows"] == 3
    assert facts["details_balance"]["rows_with_gas_and_electricity"] == 1
    assert facts["balance_totals_agree"] is False
    assert facts["widget_balance"]["equals_unpaid_bills"] is False


@pytest.mark.parametrize("name", ["contract_number", "accountNumber"])
def test_engie_other_account_fields(start: Start, name: str) -> None:
    server = Engie()
    place = server.data[PLACES]["data"]["places_of_consumption"][0]
    place["cont_contract"] = [{name: "5001234567"}]
    assert start(engie.PROVIDER, server).report["facts"]["contract_accounts_found"] == 1


def test_engie_without_accounts_asks_for_no_balance(start: Start) -> None:
    server = Engie()
    del server.data[PLACES]["data"]["places_of_consumption"][0]["cont_contract"]
    facts = start(engie.PROVIDER, server).report["facts"]
    assert WIDGET not in server.seen
    assert DETAILS not in server.seen
    assert facts["contract_accounts_found"] == 0
    assert facts["contract_accounts_per_location"] == [0]
    assert facts["widget_balance"] is None


def share(start: Start, place: Any, divisions: Any) -> Any:
    server = Engie()
    server.data[PLACES]["data"]["places_of_consumption"][0]["cont_contract"] = place
    server.data[DIVISIONS] = divisions
    return start_one(start, engie.PROVIDER, server)["facts"][
        "gas_and_electricity_share_contract_account"
    ]


def test_engie_shared_contract_account(start: Start) -> None:
    one, two = "5001234567", "5001234568"
    both = [{"division": "gaz"}, {"division": "electricitate"}]
    only = "cannot be answered: only one service"
    accounts = [{"contract_account_number": one}, {"contract_account_number": two}]
    assert share(start, accounts[:1], both) == "yes"
    assert share(start, accounts, both) == "not clear from the answers"
    assert share(start, accounts[:1], both[:1]) == only
    assert (
        share(start, accounts[:1], [*both[:1], {"division": "02"}]) == "not clear from the answers"
    )
    assert share(start, accounts[:1], {"error": True}) == "not clear from the answers"
    named = [
        {"division": "gaz", "contract_account": one},
        {"division": "electricitate", "contract_account": two},
    ]
    assert share(start, accounts, named) == "no"


def test_engie_bills_by_status_and_remaining(start: Start) -> None:
    server = Engie()
    server.data[HISTORY] = [
        {"invoice_number": f"INV70080{n}", **bill}
        for n, bill in enumerate[dict[str, Any]](
            [
                {"status": "achitata", "rest_de_plata": "10,00"},
                {"status": "achitata"},
                {"status": "restanta", "rest_de_plata": 0},
                {"status": "restanta", "rest_de_plata": "-5,00"},
                {"status": 3, "rest_de_plata": 0},
                {"status": 3, "rest_de_plata": "10,00"},
                {"status": "Ioana"},
            ]
        )
    ]
    result = start(engie.PROVIDER, server)
    assert_private(result)
    facts = result.report["facts"]
    assert facts["paid_looking_bills"] == NO_BILLS | {"remaining_positive": 1, "missing": 1}
    assert facts["unpaid_looking_bills"] == NO_BILLS | {
        "remaining_zero": 1,
        "remaining_negative": 1,
    }
    assert facts["unrecognised_bills"] == NO_BILLS | {
        "remaining_zero": 1,
        "remaining_positive": 1,
        "missing": 1,
    }
    assert facts["status_values"] == {
        "status": ["achitata", "code:3", "restanta", "str:unrecognised-status"]
    }
    assert facts["widget_balance"]["equals_unpaid_bills"] is None


def test_engie_falls_back_to_the_other_history(start: Start) -> None:
    server = Engie(**{"invoices/history-only": httpx.Response(404, json={"message": "Ioana"})})
    server.data["/myservices/v1/invoices/history/5007654321"] = {"data": {"invoices": []}}
    result = start(engie.PROVIDER, server)
    assert_private(result)
    assert "/myservices/v1/invoices/history/5007654321" in server.seen
    assert result.report["facts"]["bills_per_location"] == [0]


@pytest.mark.parametrize("status", [401, 403, 500])
def test_engie_refresh_fails(start: Start, status: int) -> None:
    server = Engie(**{"/oauth/token": httpx.Response(status, json={"error": "invalid_grant"})})
    result = start(engie.PROVIDER, server)
    assert server.seen[-1] == "/oauth/token"
    facts = result.report["facts"]
    assert facts["token_refresh_worked"] is False
    assert facts["refresh_returned_new_refresh_token"] is None
    assert facts["read_with_new_token_worked"] is None
    assert facts["bills"] == 2


def test_engie_new_token_is_not_accepted(start: Start) -> None:
    server = Engie()

    def handler(request: httpx.Request) -> httpx.Response:
        if ACCESS_2 in request.headers.get("authorization", ""):
            return httpx.Response(401, json={})
        return server(request)

    facts = start(engie.PROVIDER, handler).report["facts"]
    assert facts["token_refresh_worked"] is True
    assert facts["read_with_new_token_worked"] is False
    assert facts["bills"] == 2


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("name", "last"),
    [("placesofconsumption", PLACES), ("invoices/history-only", HISTORY), ("contracts", CONTRACTS)],
)
def test_engie_stops_when_refused(start: Start, name: str, last: str, status: int) -> None:
    server = Engie(**{name: httpx.Response(status, json={"message": "Ioana"})})
    result = start(engie.PROVIDER, server)
    assert server.seen[-1] == last
    assert server.seen.count(last) == 1
    assert (result.code, result.report["result"]) == (1, Outcome.REFUSED)
    assert_private(result)
    if name == "contracts":
        assert result.report["facts"]["bills"] == 2


def test_engie_login_ignores_tokens_outside_data(start: Start) -> None:
    server = Engie()
    login = {"meta": {"token": "not-the-one"}, "user": {}, "data": {"token": ACCESS}}
    server.data[f"{BASE}/login"] = login
    result = start(engie.PROVIDER, server)
    assert server.requests[1].headers["authorization"] == f"Bearer {ACCESS}"
    facts = result.report["facts"]
    assert facts["token_refresh_worked"] is None
    assert facts["read_with_new_token_worked"] is None


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"message": EMAIL}),
        httpx.Response(400, json={"message": EMAIL}),
        httpx.Response(200, json={"error": True, "message": LOGIN_WORD}),
        httpx.Response(200, json={"data": {}}),
    ],
)
def test_engie_login_refused(start: Start, answer: httpx.Response) -> None:
    server = Engie(login=answer)
    result = start(engie.PROVIDER, server)
    assert len(server.seen) == 1
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert_private(result)


# --- Both ---


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (html(IMPERVA), Outcome.BOT_PROTECTION),
        (html(IMPERVA, 403), Outcome.BOT_PROTECTION),
        (html("<p>Site in lucru, Ioana</p>", 503), Outcome.WEB_PAGE),
        (httpx.Response(200, content=b"<!-- x --><html lang='ro'>"), Outcome.WEB_PAGE),
        (httpx.Response(200, content=b"\n<!DOCTYPE html><html></html>"), Outcome.WEB_PAGE),
        (httpx.Response(429, json={}), Outcome.TOO_MANY),
        (httpx.Response(302, headers={"location": "https://evil.example/"}), Outcome.HTTP_ERROR),
        (httpx.Response(200, content=b"Ioana"), Outcome.NOT_UNDERSTOOD),
        (httpx.Response(200, headers={"content-encoding": "br"}), Outcome.NOT_UNDERSTOOD),
        (httpx.Response(200, json={"incidentId": "7-1"}), Outcome.BOT_PROTECTION),
        (httpx.Response(502, json={"error": True}), Outcome.HTTP_ERROR),
    ],
)
@pytest.mark.parametrize("provider", [ppc.PROVIDER, engie.PROVIDER], ids=["ppc", "engie"])
def test_unusable_login_answers_stop_the_run(
    start: Start, provider: Provider[Any], answer: httpx.Response, outcome: Outcome
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer

    result = start(provider, handler)
    assert len(seen) == 1
    assert result.code == 1
    assert result.report["result"] == outcome
    assert_private(result)


def test_a_page_of_comments_is_recognised_in_linear_time() -> None:
    script = (
        "import common\n"
        "assert common._HTML.match('<!---->' * 50_000 + 'x') is None\n"
        "assert common._HTML.match('<!-- a -- > b -->' * 50_000 + '<html>')\n"
    )
    # In its own process: a pattern that backtracks cannot be interrupted from here.
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], cwd=Path(common.__file__).parent, check=True, timeout=20
    )


def test_web_page_later_stops_the_run(start: Start) -> None:
    server = Engie(placesofconsumption=html(IMPERVA))
    result = start(engie.PROVIDER, server)
    assert len(server.seen) == 2
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert "bot protection" in result.terminal
    assert_private(result)


def test_network_error_says_nothing_private(start: Start) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed for {LOGIN_WORD}")

    result = start(ppc.PROVIDER, handler)
    assert result.report["result"] == Outcome.NETWORK
    assert_private(result)


def test_request_limit(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "MAX_REQUESTS", 3)
    server = Engie()
    result = start(engie.PROVIDER, server)
    assert len(server.seen) == 3
    assert result.report["result"] == Outcome.LIMIT


def test_a_leaking_shape_writes_nothing(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "shape", lambda value, **options: {"<items>": value})
    result = start(ppc.PROVIDER, Ppc())
    assert result.code == 1
    assert result.text is None
    assert "redaction check failed" in result.terminal
    assert_private(result)


def test_data_with_a_web_page_content_type_is_read(start: Start) -> None:
    for provider, server in ((ppc.PROVIDER, Ppc()), (engie.PROVIDER, Engie())):

        def handler(request: httpx.Request, inner: Handler = server) -> httpx.Response:
            answer = inner(request)
            return httpx.Response(200, html=answer.text)

        report = start_one(start, provider, handler)
        assert report["result"] == Outcome.OK
        assert report["facts"]["bills"] == 2


def start_one(start: Start, provider: Provider[Any], handler: Handler) -> Any:
    result = start(provider, handler)
    assert_private(result)
    assert result.path is not None
    result.path.unlink()
    return result.report


@pytest.mark.parametrize("leak", ["Ștefănescu", "Client Ștefănescu", "Lalelelor", LOGIN_WORD])
def test_a_status_that_is_not_a_status_word(start: Start, leak: str) -> None:
    server = Engie()
    server.data[HISTORY]["data"][0]["status"] = leak
    server.data[CONTRACTS] = {"status": leak}
    result = start(engie.PROVIDER, server)
    values = result.report["facts"]["status_values"]
    assert values == {"status": ["achitata", "str:unrecognised-status"]}
    assert leak not in str(result.text)
    assert_private(result)


@pytest.mark.parametrize(
    "key", ["Ioana_Stefanescu", "StefanescuIoana", "Bloc12", "B12ABC", "infratirii"]
)
def test_a_field_name_that_is_data(start: Start, key: str) -> None:
    server = Engie()
    server.data[HISTORY]["data"][0][key] = {"unpaid": "10,00", f"{key}_status": "x"}
    result = start(engie.PROVIDER, server)
    assert result.code == 0
    assert key not in str(result.text)
    assert_private(result)


def test_a_field_name_from_the_email(start: Start) -> None:
    server = Engie()
    server.data[CONTRACTS] = {"example": 1, "contracts": 1}
    result = start(engie.PROVIDER, server)
    assert result.report["shapes"]["contracts"]["shape"] == {"<key>": "int", "contracts": "int"}


def test_the_terminal_shows_no_folder_outside_the_project(start: Start) -> None:
    result = start(ppc.PROVIDER, Ppc())
    assert result.path is not None
    assert str(result.path.parent) not in result.terminal
    assert result.path.name in result.terminal


def test_paths_are_shown_relative_to_the_project() -> None:
    assert common.shown(common.OUTPUT / "ppc.json") == "discovery-output/ppc.json"


@pytest.mark.parametrize("password", ["Neachitata", "status", "str:date(dd.mm.yyyy)"])
def test_password_is_searched_everywhere(
    start: Start, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": password)
    result = start(engie.PROVIDER, Engie())
    assert result.text is None


def test_unexpected_errors_show_no_details(start: Start) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"{EMAIL} {LOGIN_WORD}")

    result = start(ppc.PROVIDER, handler)
    assert result.code == 1
    assert result.text is None
    assert "RuntimeError" in result.terminal
    assert "Traceback" not in result.terminal
    assert_private(result)


def test_ctrl_c_exits_cleanly(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(request: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    result = start(ppc.PROVIDER, interrupted)
    assert (result.code, result.text) == (130, None)

    def at_prompt(prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", at_prompt)
    result = start(ppc.PROVIDER, Ppc())
    assert (result.code, result.text) == (130, None)
    assert "Stopped" in result.terminal


def test_a_password_that_would_be_visible_is_not_asked_for(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    def visible(prompt: str = "") -> str:
        warnings.warn("echo", getpass.GetPassWarning, stacklevel=2)
        return LOGIN_WORD

    monkeypatch.setattr(getpass, "getpass", visible)
    server = Ppc()
    result = start(ppc.PROVIDER, server)
    assert result.code == 1
    assert server.seen == []
    assert "cannot hide" in result.terminal


def test_a_second_run_keeps_the_first_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("builtins.input", lambda prompt="": EMAIL)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": LOGIN_WORD)

    async def pause(seconds: float) -> None:
        await asyncio.sleep(0)

    for _ in range(2):
        transport = httpx.MockTransport(Ppc())
        assert run(ppc.PROVIDER, transport=transport, pause=pause, folder=tmp_path) == 0
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1.147,78 lei", "1147.78"),
        ("1,147.78", "1147.78"),
        ("168,80", "168.80"),
        ("22,24-", "-22.24"),
        ("-22.24", "-22.24"),
        (0, "0"),
        ("1.147", None),
        ("15.01.2026", None),
        ("Ioana", None),
        (True, None),
        (None, None),
    ],
)
def test_amount(value: Any, expected: str | None) -> None:
    assert (None if (found := amount(value)) is None else str(found)) == expected


# --- Digi ---

DIGI = "https://www.digi.ro"
SMS_CODE = "493817"
PHONE_HASH = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
PHONE_HASH_2 = "a0b1c2d3e4f5061728394a5b6c7d8e9f"
MAIL_HASH = "11223344556677889900aabbccddeeff"
SESSION_COOKIE = "s3ss10n-c00k1e-v4lue"
TRUST_COOKIE = "tru5ted-dev1ce-v4lue"
PERSONAL += [
    SMS_CODE, PHONE_HASH, PHONE_HASH_2, MAIL_HASH, SESSION_COOKIE, TRUST_COOKIE, "0721 ***",
    "0722", "70080011", "70080012", "70080013", "70080014", "70080015", "DGI700800", "987654",
    "987655", "ionescu", "Lalelelor", "15-12-2026", "15-01-2027", "1.147,78 LEI", "45,00",
    "secret-csrf-value",
]  # fmt: skip

CAPTCHA_SCRIPT = '<script src="https://www.google.com/recaptcha/api.js"></script>'
# Data where a careless outline would pick it up: in class names, attribute names and values.
LEAKY = (
    "client-Ștefănescu CL-900100 p0721000111 user_ionescu 0721000111 07-21-00-01-11 "
    "Lalelelor Ioana-row"
)


def page(body: str, *, status: int = 200, cookies: tuple[str, ...] = ()) -> httpx.Response:
    text = f"<!DOCTYPE html><html><head>{CAPTCHA_SCRIPT}</head><body>{body}</body></html>"
    headers = [("content-type", "text/html; charset=utf-8"), *(("set-cookie", c) for c in cookies)]
    return httpx.Response(status, headers=headers, content=text.encode())


def redirect(to: str, *cookies: str) -> httpx.Response:
    headers = [("location", to), *(("set-cookie", c) for c in cookies)]
    return httpx.Response(302, headers=headers)


LOGIN_FORM = (
    '<form><input type="text" name="signin-input-email">'
    '<input type="password" name="signin-input-password"></form>'
)
TWO_FA = (
    '<form id="my-account-2fa">'
    '<input type="hidden" name="csrf" value="secret-csrf-value">'
    '<select name="form-my-account-2fa-send-phone">'
    f'<option value="{PHONE_HASH}">0721 *** 111</option>'
    f'<option value="{PHONE_HASH_2}">0722 *** 222</option></select>'
    f'<input type="hidden" name="form-email-confirm" value="{MAIL_HASH}"></form>'
)
ADDRESSES = (
    "<form><h1>address-select</h1>"
    '<input type="radio" name="address" id="a1" value="987654">'
    '<label for="a1">Strada Înfrățirii 7, București</label>'
    '<input type="radio" name="address" id="a2" value="987655">'
    '<label for="a2">Strada Lalelelor 3, Ilfov</label></form>'
)


def digi_row(number: str, key: str, price: str, bill_id: str = "") -> str:
    button = (
        '<div class="my-account-tbl-col select check">'
        f'<button data-invoices-id="{bill_id}">Plătește</button></div>'
        if bill_id
        else ""
    )
    return (
        f'<div class="my-account-tbl-row {LEAKY}" data-invoice-address="{key}" '
        f'data-ionescu="Ioana" data-5001234567="x" title="Ștefănescu">{button}'
        '<div class="my-account-tbl-col date">15-12-2026</div>'
        '<div class="my-account-tbl-col description">'
        f"Factura {number} <span>15-01-2027</span></div>"
        f'<div class="my-account-tbl-col amount">{price} LEI</div></div>'
    )


ADDRESS_KEY = "address-strada_infratirii_7"
ARCHIVE_IDS = ["70080012", "70080013", "70080014", "70080015"]


def digi_invoices(ids: list[str], *, key: str = ADDRESS_KEY) -> str:
    config = json.dumps([{"id": number} for number in ids])
    archive = "".join(digi_row(f"DGI70080{n}", key, "45,00") for n in range(1, 5))
    return (
        f'<select><option id="address-all">Toate adresele</option>'
        f'<option id="{key}">Strada Înfrățirii 7</option></select>'
        "<h3>Facturi curente</h3>"
        f'<div class="my-account-tbl ionescu">{digi_row("DGI700800", key, "1.147,78", "70080011")}'
        "</div><h3>Facturi achitate</h3>"
        f'<div class="my-account-tbl">{archive}</div>'
        f'<script id="client-invoices-cfg" type="application/json">{config}</script>'
    )


def digi_details(bill_id: str) -> str:
    current = bill_id == "70080011"
    number = f"DGI70080{int(bill_id) - 70080011}"
    total, rest, status = (
        ("1.147,78", "1.147,78", "Neachitată") if current else ("45,00", "0", "Achitată")
    )
    return (
        f'<div class="popup-content {LEAKY}"><h2>Factura {number} din data de 15-12-2026</h2>'
        f"<div><span>Total</span><span>{total} LEI</span></div>"
        f"<div><span>Rest</span><span>{rest} LEI</span></div>"
        f"<div><span>Status</span><span>{status}</span></div>"
        '<div class="popup-content-item"><div class="name">Internet Ioana</div>'
        f'<div class="price">{total} LEI</div></div>'
        f'<a href="/my-account/invoices/pdf-download?id={bill_id}">PDF</a></div>'
    )


class Digi:
    def __init__(self, **answers: httpx.Response) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self.requests: list[httpx.Request] = []
        self.ids = ["70080011", *ARCHIVE_IDS]
        self.key = ADDRESS_KEY

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.url.scheme, request.url.host) == ("https", "www.digi.ro")
        step = f"{request.method} {request.url.path}"
        self.seen.append(step)
        self.requests.append(request)
        name = step.rpartition("/")[2].replace("-", "_")
        by_name = self.answers.get(name) if request.method == "POST" else None
        return by_name or self.answers.get(step) or self.usual(request, step)

    def usual(self, request: httpx.Request, step: str) -> httpx.Response:
        match step:
            case "POST /auth/login":
                return redirect(
                    "/auth/2fa?redirectTo=%2F",
                    f"DIGI_SESSID={SESSION_COOKIE}; Path=/; HttpOnly; Secure",
                )
            case "GET /auth/2fa":
                return page(TWO_FA)
            case "POST /api-post-2fa-send-code":
                return httpx.Response(200, json={"success": True})
            case "POST /api-post-2fa-validate-code":
                trusted = f"trusted_2fa_1234567={TRUST_COOKIE}; Path=/; Max-Age=7776000; Secure"
                return httpx.Response(200, json={"success": True}, headers={"set-cookie": trusted})
            case "GET /auth/address-select":
                return page(ADDRESSES)
            case "POST /store/address-confirm-existing":
                return redirect("/my-account")
            case "GET /my-account":
                return page('<div class="my-account">Bun venit, Ioana Ștefănescu</div>')
            case "GET /my-account/invoices":
                return page(digi_invoices(self.ids, key=self.key))
            case "POST /my-account/invoices/details":
                fragment = digi_details(request.url.params["invoice_id"])
                return httpx.Response(200, html=fragment)
        raise AssertionError(step)


def typed(monkeypatch: pytest.MonkeyPatch, choice: str = "1", code: str = SMS_CODE) -> list[str]:
    prompts: list[str] = []

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        if prompt.startswith("Email"):
            return EMAIL
        return code if "code you received" in prompt else choice

    monkeypatch.setattr("builtins.input", answer)
    return prompts


def form_of(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode(), keep_blank_values=True)


def test_digi_full_run(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = typed(monkeypatch)
    server = Digi()
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert_private(result)
    assert server.seen == [
        "POST /auth/login",
        "GET /auth/2fa",
        "POST /api-post-2fa-send-code",
        "POST /api-post-2fa-validate-code",
        "GET /auth/address-select",
        "POST /store/address-confirm-existing",
        "GET /my-account/invoices",
        *["POST /my-account/invoices/details"] * 4,
    ]
    assert result.waits == [1.0] * 10
    assert len([p for p in prompts if "code you received" in p]) == 1
    assert "ending 111" in result.terminal and "e-mail" in result.terminal
    login = form_of(server.requests[0])
    assert login["signin-input-email"] == [EMAIL]
    assert login["signin-input-password"] == [LOGIN_WORD]
    assert form_of(server.requests[2]) == {"action": ["myAccount2FASend"], "phone": [PHONE_HASH]}
    assert form_of(server.requests[3]) == {
        "action": ["myAccount2FAVerify"],
        "phone": [PHONE_HASH],
        "code": [SMS_CODE],
    }
    assert form_of(server.requests[5])["address"] == ["987654"]
    assert [r.url.params["invoice_id"] for r in server.requests[7:]] == [
        "70080011",
        *ARCHIVE_IDS[:3],
    ]
    report = result.report
    assert report["result"] == Outcome.OK
    facts = report["facts"]
    outlines, cookies = facts.pop("outlines"), facts.pop("cookies")
    assert facts == {
        "complete": True,
        "captcha_asked": False,
        "invisible_captcha_seen": True,
        "protection_mark_seen": False,
        "steps": ["two factor", "code sent", "code accepted", "address select", "account"],
        "code_destinations": ["sms", "sms", "email"],
        "current_rows": 1,
        "archived_rows": 4,
        "cfg_ids": 5,
        "cfg_agrees_with_rows": True,
        "current_ids_in_cfg": True,
        "current_heading_found": True,
        "archive_heading_found": True,
        "details_current": {
            "checked": 1,
            "same_number": 1,
            "same_date": 1,
            "same_amount": 1,
        },
        "details_archived": {
            "checked": 3,
            "same_number": 3,
            "same_date": 3,
            "same_amount": 3,
        },
        "archived_left_zero": True,
        "status_words": ["Achitată", "Neachitată"],
        "amount_formats": [
            "str:decimal(,)+currency",
            "str:decimal(.,)+currency",
            "str:digits+currency",
        ],
        "date_formats": ["str:date(dd-mm-yyyy)"],
        "addresses": 2,
        "address_keys": ["made from the address"],
        "send_reply_json": True,
        "check_reply_json": True,
        "confirm_reply_json": None,
        "details_failed": 0,
    }
    assert cookies == [
        {"name": "DIGI_SESSID", "lifetime_days": None},
        {"name": "trusted", "lifetime_days": 90},
    ]
    (row,) = outlines["current"]
    assert row["tag"] == "div"
    assert row["classes"] == ["my-account-tbl-row", "<key>"]
    assert row["attributes"] == ["data-invoice-address", "<key>", "title"]
    assert [child["classes"][-1] for child in row["children"]] == [
        "check",
        "date",
        "description",
        "amount",
    ]
    assert outlines["lists"][0] == {"tag": "div", "classes": ["my-account-tbl", "<key>"],
                                    "attributes": []}  # fmt: skip
    assert outlines["details"][0]["classes"] == ["popup-content", "<key>"]


def test_digi_sends_the_code_by_email_when_chosen(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch, choice="3")
    server = Digi()
    assert start(digi.PROVIDER, server).code == 0
    assert form_of(server.requests[2]) == {
        "action": ["myAccount2FASend"],
        "form-email-confirm": [MAIL_HASH],
    }
    assert form_of(server.requests[3])["form-email-confirm"] == [MAIL_HASH]


@pytest.mark.parametrize("choice", ["", "0", "4", "x"])
def test_digi_sends_no_code_without_a_choice(
    start: Start, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    typed(monkeypatch, choice=choice)
    server = Digi()
    result = start(digi.PROVIDER, server)
    assert server.seen == ["POST /auth/login", "GET /auth/2fa"]
    assert result.report["result"] == Outcome.NO_CODE
    assert_private(result)


def test_digi_single_phone_from_a_hidden_field_still_needs_a_choice(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = typed(monkeypatch, choice="")
    form = f'<form id="2fa"><input type="hidden" name="phone" value="{PHONE_HASH}"></form>'
    server = Digi(**{"GET /auth/2fa": page(form)})
    result = start(digi.PROVIDER, server)
    assert result.report["facts"]["code_destinations"] == ["sms"]
    assert len(prompts) == 2
    assert len(server.seen) == 2


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (httpx.Response(200, json={"success": False, "message": "Ioana"}), Outcome.CODE_REFUSED),
        (httpx.Response(403, json={"message": "Ioana"}), Outcome.CODE_REFUSED),
        (httpx.Response(401, json={}), Outcome.CODE_REFUSED),
        (httpx.Response(400, json={"success": False}), Outcome.CODE_REFUSED),
        (httpx.Response(422, text="Ioana"), Outcome.CODE_REFUSED),
        (httpx.Response(500, json={}), Outcome.HTTP_ERROR),
    ],
)
def test_digi_refused_code_is_not_tried_again(
    start: Start, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response, outcome: Outcome
) -> None:
    typed(monkeypatch)
    server = Digi(api_post_2fa_validate_code=answer)
    result = start(digi.PROVIDER, server)
    assert server.seen.count("POST /api-post-2fa-send-code") == 1
    assert server.seen[-1] == "POST /api-post-2fa-validate-code"
    assert server.seen.count(server.seen[-1]) == 1
    assert result.report["result"] == outcome
    assert_private(result)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"success": False, "message": "Ioana"}),
        httpx.Response(429, json={}),
    ],
)
def test_digi_failed_sending_stops_without_asking_for_the_code(
    start: Start, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    prompts = typed(monkeypatch)
    server = Digi(api_post_2fa_send_code=answer)
    result = start(digi.PROVIDER, server)
    assert server.seen.count("POST /api-post-2fa-send-code") == 1
    assert server.seen[-1] == "POST /api-post-2fa-send-code"
    assert not [p for p in prompts if "code you received" in p]
    assert result.code == 1
    assert_private(result)


def test_digi_ctrl_c_while_the_code_is_awaited(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(prompt: str = "") -> str:
        if "code you received" in prompt:
            signal.raise_signal(signal.SIGINT)
        return EMAIL if prompt.startswith("Email") else "1"

    monkeypatch.setattr("builtins.input", answer)
    server = Digi()
    result = start(digi.PROVIDER, server)
    assert (result.code, result.text) == (130, None)
    assert server.seen[-1] == "POST /api-post-2fa-send-code"
    assert_private(result)


def test_digi_sent_back_to_the_sign_in_page(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    server = Digi(login=redirect("/auth/login"))
    server.answers["GET /auth/login"] = page("<h1>my-account</h1>")
    result = start(digi.PROVIDER, server)
    assert server.seen == ["POST /auth/login", "GET /auth/login"]
    assert result.report["result"] == Outcome.LOGIN_REFUSED


def test_digi_no_code_typed(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch, code="")
    server = Digi()
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == "POST /api-post-2fa-send-code"
    assert result.report["result"] == Outcome.NO_CODE


@pytest.mark.parametrize(("widget", "asked"), [("", False), ('<div class="g-recaptcha">', True)])
def test_digi_refused_login(
    start: Start, monkeypatch: pytest.MonkeyPatch, widget: str, asked: bool
) -> None:
    typed(monkeypatch)
    server = Digi(login=page(widget + LOGIN_FORM))
    result = start(digi.PROVIDER, server)
    assert len(server.seen) == 1
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert result.report["facts"]["captcha_asked"] is asked
    assert_private(result)


@pytest.mark.parametrize(
    "answer",
    [
        html(IMPERVA),
        html(IMPERVA, 403),
        page('<div id="cf-chl-widget">signin-input</div>', status=403),
        html("<html><body>Please solve the captcha</body></html>"),
        httpx.Response(200, text="Please solve the captcha"),
    ],
)
def test_digi_bot_protection_stops_the_run(
    start: Start, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    typed(monkeypatch)
    server = Digi(login=answer)
    result = start(digi.PROVIDER, server)
    assert len(server.seen) == 1
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert_private(result)


@pytest.mark.parametrize(
    "to",
    [
        "https://evil.example/my-account",
        "http://www.digi.ro/my-account",
        "https://www.digi.ro:8443/x",
        "https://[",
    ],
)
def test_digi_redirect_away_is_not_followed(
    start: Start, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    typed(monkeypatch)
    server = Digi(login=redirect(to))
    result = start(digi.PROVIDER, server)
    assert server.seen == ["POST /auth/login"]
    assert result.code == 1
    assert result.report["result"] in (Outcome.NOT_UNDERSTOOD, Outcome.HTTP_ERROR)
    assert_private(result)


def test_digi_redirect_that_keeps_the_body_is_not_followed(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(login=httpx.Response(307, headers={"location": "/auth/2fa"}))
    result = start(digi.PROVIDER, server)
    assert len(server.seen) == 1
    assert result.report["result"] == Outcome.HTTP_ERROR


def test_digi_endless_redirects_end(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/2fa": redirect("/auth/2fa")})
    result = start(digi.PROVIDER, server)
    assert len(server.seen) == 6
    assert result.report["result"] == Outcome.HTTP_ERROR


def test_digi_session_lost_while_reading(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /my-account/invoices": redirect("/auth/login")})
    server.answers["GET /auth/login"] = page(LOGIN_FORM)
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == "GET /auth/login"
    assert result.report["result"] == Outcome.REFUSED
    assert result.report["facts"]["current_rows"] is None
    assert result.report["facts"]["cookies"]
    assert_private(result)


def test_digi_stops_at_the_first_refused_bill(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(details=page("", status=403))
    result = start(digi.PROVIDER, server)
    assert server.seen.count("POST /my-account/invoices/details") == 1
    assert result.report["result"] != Outcome.OK
    assert result.report["facts"]["archived_rows"] == 4
    assert_private(result)


def test_digi_lists_that_disagree(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    server = Digi()
    server.ids = ["70080011", *ARCHIVE_IDS[1:]]
    server.key = "address-55667788"
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    facts = result.report["facts"]
    assert (facts["cfg_ids"], facts["cfg_agrees_with_rows"]) == (4, False)
    # The position now names the next bill, so the details no longer match the rows.
    assert facts["details_archived"]["same_number"] == 0
    assert facts["address_keys"] == ["id"]
    assert "55667788" not in str(result.text)


def test_digi_stays_within_the_request_limit(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    rows = "".join(digi_row("DGI700800", ADDRESS_KEY, "1,00", str(70080100 + n)) for n in range(60))
    server = Digi(**{"GET /my-account/invoices": page(rows)})
    server.answers["details"] = httpx.Response(200, html=digi_details("70080011"))
    result = start(digi.PROVIDER, server)
    assert len(server.seen) == 40
    assert result.report["result"] == Outcome.LIMIT
    assert result.report["facts"]["current_rows"] == 60


def assert_honest(request: httpx.Request, origin: str, referer: str) -> None:
    headers = request.headers
    assert headers["user-agent"] == "DiscoveryScript/1.0"
    assert (headers["origin"], headers["referer"]) == (origin, referer)
    assert headers["accept-language"].startswith("ro-RO")
    assert headers["accept"]
    names = ("mozilla", "chrome", "safari", "firefox", "webkit", "gecko", "edg/", "windows nt")
    assert not [name for name in names if name in str(headers).casefold()]


def test_digi_headers_name_the_site_and_the_script(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi()
    assert start(digi.PROVIDER, server).code == 0
    for request in server.requests:
        assert_honest(request, DIGI, DIGI)
        if request.method == "POST":
            assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        else:
            assert "content-type" not in request.headers


MARK = '<script src="/_Incapsula_Resource?SWJIYLWA=719d"></script>'


def marked(answer: httpx.Response) -> httpx.Response:
    """The same page with the script that Imperva puts into ordinary pages."""
    headers = [(k, v) for k, v in answer.headers.multi_items() if k != "content-length"]
    body = answer.text + MARK
    return httpx.Response(answer.status_code, headers=headers, content=body.encode())


@pytest.mark.parametrize(
    "step",
    [
        "GET /auth/2fa",
        "GET /auth/address-select",
        "GET /my-account/invoices",
        "POST /my-account/invoices/details",
    ],
)
def test_digi_goes_on_when_an_expected_page_has_a_mark(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    typed(monkeypatch)
    server = Digi()

    def handler(request: httpx.Request) -> httpx.Response:
        answer = server(request)
        return marked(answer) if f"{request.method} {request.url.path}" == step else answer

    result = start(digi.PROVIDER, handler)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["protection_mark_seen"] is True
    assert result.report["facts"]["details_current"]["same_number"] == 1
    assert_private(result)


def test_digi_refused_login_form_with_a_mark_is_a_refused_login(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(login=marked(page(LOGIN_FORM)))
    result = start(digi.PROVIDER, server)
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert result.report["facts"]["protection_mark_seen"] is True


# Everything the script looks for, but only as words: in text, comments, scripts and values.
WORDS = (
    "signin-input-email signin-input-password form-my-account-2fa-send-phone address-select "
    "my-account-tbl-row data-invoice-address client-invoices-cfg popup-content-item "
    "/my-account/invoices/pdf-download"
)
CHALLENGE = (
    f"<h1>{WORDS}</h1><!-- {WORDS} --><script>var a = '{WORDS}';</script>"
    f'<div title="{WORDS}" data-words="{WORDS}">Please solve the captcha</div>'
    '<input type="radio" name="answer" value="1"><input type="hidden" name="email" value="x">'
    '<input name="signin-input-password">'
    '<iframe src="/_Incapsula_Resource?x=1">Request unsuccessful.</iframe>'
)


@pytest.mark.parametrize(
    "step",
    [
        "POST /auth/login",
        "GET /auth/2fa",
        "POST /api-post-2fa-send-code",
        "GET /auth/address-select",
        "POST /store/address-confirm-existing",
        "GET /my-account/invoices",
        "POST /my-account/invoices/details",
    ],
)
@pytest.mark.parametrize(
    "answer",
    [page(CHALLENGE), html(IMPERVA), page(f'<div id="cf-chl-widget">{WORDS}</div>')],
    ids=["words only", "block page", "cloudflare"],
)
def test_digi_unrecognised_page_with_a_mark_stops_at_once(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str, answer: httpx.Response
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: answer})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == step
    assert server.seen.count(step) == 1
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert_private(result)


def test_digi_redirects_to_other_pages_after_sign_in_are_not_followed(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/address-select": redirect("/")})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert "GET /" not in server.seen
    assert result.report["facts"]["steps"][-1] == "home"


def test_digi_unrecognised_home_page_with_a_mark_after_the_password_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(login=redirect("/"))
    server.answers["GET /"] = marked(page('<a href="/my-account">Contul meu</a>'))
    result = start(digi.PROVIDER, server)
    assert server.seen == ["POST /auth/login", "GET /"]
    assert result.report["result"] == Outcome.BOT_PROTECTION


# --- Vodafone ---


def jwt(**claims: Any) -> str:
    def part(data: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.{'c2lnbmF0dXJl' * 4}"


NOW = 1_800_000_000
VF_ACCESS = jwt(sub="ioana", iat=NOW, exp=NOW + 1800)
VF_REFRESH = jwt(kind="refresh", iat=NOW, exp=NOW + 86400)
VF_ACCESS_2 = jwt(sub="ioana", iat=NOW + 5, exp=NOW + 5 + 1800)
VF_REFRESH_2 = "opaque-renewed-refresh-token"
BAN_1, BAN_2 = "300400500", "300400501"
PERSONAL += [VF_ACCESS, VF_REFRESH, VF_ACCESS_2, VF_REFRESH_2, BAN_1, BAN_2, "VDF880011"]


def vf_bill(status: str, left: float, number: str = "VDF880011") -> dict[str, Any]:
    return {
        "id": number,
        "billNo": number,
        "billDate": "2026-12-01T00:00:00Z",
        "paymentDueDate": "2026-01-15",
        "amountDue": {"value": 1147.78, "unit": "RON"},
        "leftToPay": {"value": left, "unit": "RON"},
        "paymentStatus": status,
        "taxItem": [{"taxCategory": "Ioana Ștefănescu", "taxAmount": {"value": 22.24}}],
        "0721000111": "Strada Înfrățirii",
    }


class Vodafone:
    def __init__(self, **answers: httpx.Response) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self.requests: list[httpx.Request] = []
        self.bills = {
            BAN_1: [vf_bill("unpaid", 1147.78), vf_bill("paid", 0)],
            BAN_2: [vf_bill("paid", 45.0), vf_bill("Ioana", 0)],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.url.scheme, request.url.host) == ("https", "authprime.vodafone.ro")
        name = request.url.path.rpartition("/")[2]
        if name == "customerBill":
            name += request.url.params["banId"]
        self.seen.append(name)
        self.requests.append(request)
        if name in self.answers:
            return self.answers[name]
        if name == "shopcbuweb":
            data: Any = {"accessToken": VF_ACCESS_2, "refreshToken": VF_REFRESH_2}
        elif name == "userinfo":
            data = {"vfOdsBan": BAN_1, "vfAccountName": "Ioana Ștefănescu", "sub": "ioana"}
        elif name == "contact-roles":
            data = [
                {"entityClass": "Ban", "entityId": BAN_1, "roleName": "Titular"},
                {"entityClass": "BillingAccount", "entityId": BAN_2},
                {"entityClass": "Subscriber", "entityId": "0721000111"},
            ]
        else:
            data = self.bills[request.url.params["banId"]]
        return httpx.Response(200, json=data)


def paste(monkeypatch: pytest.MonkeyPatch, text: str) -> list[str]:
    """Stand in for the keyboard; what is left unread is returned."""
    keys = list(text)

    @contextlib.contextmanager
    def keyboard() -> Any:
        yield lambda: keys.pop(0) if keys else "\x04"

    monkeypatch.setattr(vodafone, "keys", keyboard)
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("asked for an email"))
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": pytest.fail("asked for a password"))
    return keys


TOKENS = json.dumps({"accessToken": VF_ACCESS, "refreshToken": VF_REFRESH})


def test_vodafone_full_run(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone()
    result = start(vodafone.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert_private(result)
    assert server.seen == [
        "shopcbuweb",
        "userinfo",
        "contact-roles",
        f"customerBill{BAN_1}",
        f"customerBill{BAN_2}",
    ]
    assert result.waits == [1.0] * 4
    assert json.loads(server.requests[0].content) == json.loads(TOKENS)
    assert "authorization" not in server.requests[0].headers
    for request in server.requests[1:]:
        assert request.headers["authorization"] == f"Bearer {VF_ACCESS_2}"
    assert result.report["facts"] == {
        "complete": True,
        "billing_accounts": 2,
        "found_in_userinfo_only": 0,
        "found_in_contact_roles_only": 1,
        "found_in_both": 1,
        "roles_with_unknown_class": 1,
        "renewal_returned_refresh_token": True,
        "accounts_read": 2,
        "accounts_refused": 0,
        "accounts": [
            {"found_in": "both", "outcome": "ok", "bills": 2},
            {"found_in": "contact roles", "outcome": "ok", "bills": 2},
        ],
        "units": ["RON"],
        "status_words": ["paid", "str:unrecognised-status", "unpaid"],
        "left_to_pay_agrees_with_status": 2,
        "left_to_pay_contradicts_status": 1,
        "status_or_left_to_pay_unclear": 1,
        "open_bills": 2,
        "access_token_minutes": 30,
        "refresh_token_minutes": 1440,
    }
    bill = result.report["shapes"]["bills"]["shape"]["<items>"]
    assert bill["<id>"] == "str:text"
    assert bill["leftToPay"] == {"value": ["float", "int"], "unit": "str:text"}
    assert "0721000111" not in str(result.text)


def test_vodafone_headers_name_the_site_and_the_script(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone()
    assert start(vodafone.PROVIDER, server).code == 0
    for request in server.requests:
        assert_honest(request, "https://www.vodafone.ro", "https://www.vodafone.ro/")
        assert request.headers["accept"] == "application/json"
        assert request.headers["content-type"] == "application/json"


def test_vodafone_counts_unknown_role_classes_without_naming_them(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    roles = [
        {"entityClass": "Ban", "entityId": BAN_2},
        {"entityClass": "ContNouIonescu", "entityId": "0721000111"},
        {"entityClass": "Subscriber"},
        {"entityId": BAN_1},
    ]
    server = Vodafone(**{"contact-roles": httpx.Response(200, json=roles)})
    result = start(vodafone.PROVIDER, server)
    assert result.report["facts"]["roles_with_unknown_class"] == 3
    assert "Ionescu" not in str(result.text) + result.terminal
    assert_private(result)


@pytest.mark.parametrize(
    "text",
    [
        TOKENS + "\r",
        TOKENS + "\n",
        json.dumps({"baseSSO": json.loads(TOKENS), "name": "Ioana {"}) + "\r",
        json.dumps(json.loads(TOKENS), indent=2).replace("\n", "\r\n") + "\r\n",
        "   " + TOKENS + "x\b\r",
    ],
    ids=["one line", "newline", "inside baseSSO", "many lines", "spaces and backspace"],
)
def test_vodafone_takes_the_pasted_tokens(
    start: Start, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    left = paste(monkeypatch, text)
    server = Vodafone()
    assert start(vodafone.PROVIDER, server).code == 0
    assert json.loads(server.requests[0].content) == json.loads(TOKENS)
    assert left in ([], ["\n"])


def test_vodafone_takes_a_paste_of_many_thousand_characters(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    long = {"accessToken": "a" * 9000, "refreshToken": "r" * 9000}
    paste(monkeypatch, json.dumps(long) + "\r")
    server = Vodafone()
    result = start(vodafone.PROVIDER, server)
    assert result.code == 0
    assert json.loads(server.requests[0].content) == long
    assert "a" * 40 not in result.terminal + str(result.text)


@pytest.mark.parametrize(
    "text",
    [
        "\r",
        VF_ACCESS + "\r",
        "[1]\r",
        '{"accessToken": "' + VF_ACCESS + '"}\r',
        '{"accessToken": 1, "refreshToken": 2}\r',
        '{"accessToken": ' + VF_ACCESS + "}\r",
        "{" * 200_000,
    ],
)
def test_vodafone_refuses_other_text_without_repeating_it(
    start: Start, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    paste(monkeypatch, text)
    server = Vodafone()
    result = start(vodafone.PROVIDER, server)
    assert (result.code, result.text, server.seen) == (1, None, [])
    assert "Nothing was sent" in result.terminal
    assert_private(result)


def test_vodafone_ctrl_c_at_the_prompt(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    paste(monkeypatch, "{\x03")
    result = start(vodafone.PROVIDER, Vodafone())
    assert (result.code, result.text) == (130, None)


def test_vodafone_needs_a_real_terminal(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(TOKENS))
    server = Vodafone()
    result = start(vodafone.PROVIDER, server)
    assert (result.code, server.seen) == (1, [])
    assert "cannot hide" in result.terminal


@pytest.mark.parametrize("status", [400, 401, 403])
def test_vodafone_refused_renewal_is_not_repeated(
    start: Start, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(shopcbuweb=httpx.Response(status, json={"message": "Ioana"}))
    result = start(vodafone.PROVIDER, server)
    assert server.seen == ["shopcbuweb"]
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert "password" not in result.terminal.partition("Stopped early")[2]
    assert_private(result)


def test_vodafone_no_access_token_in_the_answer(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(shopcbuweb=httpx.Response(200, json={"refreshToken": VF_REFRESH_2}))
    result = start(vodafone.PROVIDER, server)
    assert server.seen == ["shopcbuweb"]
    assert result.report["result"] == Outcome.NOT_UNDERSTOOD


def test_vodafone_a_refused_account_is_recorded_and_the_others_read(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(**{f"customerBill{BAN_1}": httpx.Response(403, json={"message": "Ioana"})})
    result = start(vodafone.PROVIDER, server)
    assert server.seen[-1] == f"customerBill{BAN_2}"
    facts = result.report["facts"]
    assert (facts["accounts_refused"], facts["accounts_read"]) == (1, 1)
    assert facts["accounts"][0] == {"found_in": "both", "outcome": "refused", "bills": None}
    assert facts["accounts"][1]["bills"] == 2
    assert facts["complete"] is False
    assert result.report["requests"][3]["outcome"] == Outcome.REFUSED
    assert_private(result)


@pytest.mark.parametrize(
    "name", ["userinfo", "contact-roles", f"customerBill{BAN_1}", f"customerBill{BAN_2}"]
)
def test_vodafone_stops_when_the_session_is_refused(
    start: Start, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(**{name: httpx.Response(401, json={})})
    result = start(vodafone.PROVIDER, server)
    assert server.seen[-1] == name
    assert result.report["result"] == Outcome.REFUSED
    assert_private(result)


def hours_waited(result: Result) -> list[float]:
    return [seconds / 3600 for seconds in result.waits if seconds > 1]


@pytest.mark.parametrize(("works", "longest"), [(5, 8), (3, 2), (1, 0)])
def test_vodafone_how_long(
    start: Start, monkeypatch: pytest.MonkeyPatch, works: int, longest: int
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone()
    renewals: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("shopcbuweb"):
            renewals.append(json.loads(request.content))
            if len(renewals) > works:
                return httpx.Response(401, json={})
            number = len(renewals)
            return httpx.Response(
                200,
                json={"accessToken": f"access-{number}-xx", "refreshToken": f"refresh-{number}-xx"},
            )
        return server(request)

    result = start(vodafone.with_how_long(), handler)
    assert result.code == 0, result.terminal
    assert result.report["result"] == Outcome.OK
    assert hours_waited(result) == [1, 2, 4, 8][: min(works, 4)]
    assert len(renewals) == min(works + 1, 5)
    # Each renewal uses the pair of the one before.
    assert [r["refreshToken"] for r in renewals[1:]] == [
        f"refresh-{n}-xx" for n in range(1, len(renewals))
    ]
    expected = f"Longest pause that worked: {longest} hours" if longest else "No pause"
    assert expected in result.terminal
    assert "access-1-xx" not in result.terminal + str(result.text)


def test_vodafone_how_long_interrupted_keeps_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    paste(monkeypatch, TOKENS + "\r")

    async def pause(seconds: float) -> None:
        if seconds > 1:
            signal.raise_signal(signal.SIGINT)  # as Ctrl+C does
            await asyncio.sleep(30)

    transport = httpx.MockTransport(Vodafone())
    code = run(vodafone.with_how_long(), transport=transport, pause=pause, folder=tmp_path)
    assert code == 0
    assert len(list(tmp_path.iterdir())) == 1
    assert "Stopped waiting" in capfd.readouterr().out


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("trusted_2fa_1234567", "trusted"),
        ("XSRF-TOKEN", "XSRF_TOKEN"),
        ("incap_ses_1234_567", "incap_ses"),
        ("1234567", "<key>"),
        ("ak_bmsc", "<key>"),
        ("ionescu_session", "session"),
        ("PHPSESSID", "PHPSESSID"),
        ("Stefanescu-Ioana", "<key>"),
        ("Ionescu_123", "<key>"),
        ("x" * 50, "<key>"),
        ("user_a1b2c3", "user"),
        ("sess-ab12", "sess"),
        ("visid_incap_2413658", "visid_incap"),
    ],
)
def test_cookie_names(name: str, shown: str) -> None:
    assert common.cookie_name(name) == shown


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("my-account-tbl-row", True),
        ("data-invoice-address", True),
        ("col-md-6", True),
        ("client-invoices-cfg", True),
        ("g-recaptcha", True),
        ("user-ionescu", False),
        ("data-5001234567", False),
        ("col-07-21", False),
        ("Ștefănescu", False),
        ("row" * 20, False),
    ],
)
def test_page_names(name: str, kept: bool) -> None:
    assert page_name(name) == (name if kept else "<key>")


@pytest.mark.parametrize(
    "value", ["Ionescu", "0721000111", PHONE_HASH, SESSION_COOKIE, "CL-900100"]
)
def test_the_last_check_stops_data_in_an_outline(
    start: Start, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    typed(monkeypatch)
    monkeypatch.setattr(digi, "page_name", lambda name: value)
    result = start(digi.PROVIDER, Digi())
    assert value.casefold() not in str(result.text).casefold() + result.terminal.casefold()
    assert result.report["facts"]["left_out"] == ["outlines"]
    assert "outlines" not in result.report["facts"]
    assert result.report["facts"]["current_rows"] == 1
    assert "Left out" in result.terminal


# --- Plausible replies that must not cost the run ---


def two_fa(value: str) -> str:
    return (
        '<form><input type="hidden" name="has-email" value="1">'
        '<input type="hidden" name="step" value="0">'
        '<select name="form-my-account-2fa-send-phone">'
        '<option value="0">Alege numarul</option><option value="">-</option>'
        f'<option value="{value}">0721 *** 111</option></select></form>'
    )


def radio(value: str) -> str:
    return (
        f'<form><input type="radio" name="address" id="a1" value="{value}">'
        '<label for="a1">Strada Înfrățirii 7</label></form>'
    )


@pytest.mark.parametrize("value", ["1", "12", "0", "true"])
def test_digi_short_page_values_do_not_block_the_file(
    start: Start, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    typed(monkeypatch)
    server = Digi(
        **{"GET /auth/2fa": page(two_fa("12")), "GET /auth/address-select": page(radio(value))}
    )
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["code_destinations"] == ["sms"]
    assert "left_out" not in result.report["facts"]
    assert form_of(server.requests[2])["phone"] == ["12"]


@pytest.mark.parametrize("value", ["1", "12"])
def test_digi_short_phone_values(start: Start, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/2fa": page(two_fa(value))})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert "left_out" not in result.report["facts"]


@pytest.mark.parametrize(
    "cookie",
    [
        "ak_bmsc=0123456789Ak~zz; Path=/",
        "page=my-account; Path=/",
        "first=1; Path=/",
        "bm_sv=my-account-tbl-row; Path=/",
    ],
)
def test_digi_cookies_do_not_block_the_file(
    start: Start, monkeypatch: pytest.MonkeyPatch, cookie: str
) -> None:
    typed(monkeypatch)
    server = Digi()
    server.answers["GET /auth/2fa"] = page(TWO_FA, cookies=(cookie, "Ak=abcdefgh12; Path=/"))
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert "left_out" not in result.report["facts"]
    assert result.report["facts"]["cookies"]


def test_digi_a_cookie_value_in_the_file_drops_only_that_part(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    # A session value that happens to be a word of the outline and not of the vocabulary.
    monkeypatch.setattr(digi, "page_name", lambda name: "zzsessionvaluezz")
    server = Digi()
    server.answers["GET /auth/2fa"] = page(TWO_FA, cookies=("a=zzsessionvaluezz; Path=/",))
    result = start(digi.PROVIDER, server)
    assert result.report["facts"]["left_out"] == ["outlines"]
    assert "zzsessionvaluezz" not in str(result.text)
    assert result.report["facts"]["cookies"]


def test_digi_nothing_is_written_when_the_rest_fails_too(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": "status")
    result = start(digi.PROVIDER, Digi())
    assert result.text is None
    assert "redaction check failed" in result.terminal


WIDGET_PAGE = (
    '<a href="/my-account">Contul meu</a><div class="g-recaptcha" data-sitekey="6Lc"></div>'
)
STEPS = [
    "POST /auth/login",
    "GET /auth/2fa",
    "POST /api-post-2fa-send-code",
    "POST /api-post-2fa-validate-code",
    "GET /auth/address-select",
    "POST /store/address-confirm-existing",
    "GET /my-account/invoices",
    "POST /my-account/invoices/details",
]


@pytest.mark.parametrize("step", STEPS)
def test_digi_a_captcha_widget_on_an_unexpected_page_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: page(WIDGET_PAGE)})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == step
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert result.report["facts"]["captcha_asked"] is True


def test_digi_a_captcha_widget_beside_the_expected_form_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/2fa": page(TWO_FA + WIDGET_PAGE)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal


def test_digi_an_unknown_home_page_after_the_password_passes(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(login=redirect("/"))
    server.answers["GET /"] = page("<h1>Salut</h1>")
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert "POST /api-post-2fa-send-code" not in server.seen


HEADER_ONLY = (
    '<header><a href="/my-account">Contul meu</a></header><main class="ionescu">Ioana</main>'
)


@pytest.mark.parametrize("step", ["GET /my-account/invoices", "POST /my-account/invoices/details"])
@pytest.mark.parametrize(
    "answer",
    [page(HEADER_ONLY), httpx.Response(200, json={"data": []}), httpx.Response(200, text="")],
)
def test_digi_an_unknown_bills_page_is_not_a_success(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str, answer: httpx.Response
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: answer})
    result = start(digi.PROVIDER, server)
    assert server.seen.count(step) == 1
    assert (result.code, result.report["result"]) == (1, Outcome.NOT_UNDERSTOOD)
    assert "unrecognised" in result.report["facts"]["outlines"]
    assert_private(result)


def test_digi_an_empty_list_of_bills_needs_its_configuration(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    empty = '<script id="client-invoices-cfg" type="application/json">[]</script>'
    server = Digi(**{"GET /my-account/invoices": page(empty)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["current_rows"] == 0


REPLIES = [
    ("OK", False),
    ("1", True),
    ("true", True),
    ('"ok"', True),
    ("<p>Codul a fost trimis</p>", False),
    ("{broken", False),
    ('<script src="https://www.google.com/recaptcha/api.js"></script><p>Gata</p>', False),
    ("", None),
    ("null", None),
]


@pytest.mark.parametrize(("body", "was_json"), REPLIES)
def test_digi_any_successful_reply_to_the_actions_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch, body: str, was_json: bool | None
) -> None:
    typed(monkeypatch)

    def answer() -> httpx.Response:
        return httpx.Response(200, html=body)

    server = Digi(
        api_post_2fa_send_code=answer(),
        api_post_2fa_validate_code=answer(),
        address_confirm_existing=answer(),
    )
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    facts = result.report["facts"]
    keys = ("send_reply_json", "check_reply_json", "confirm_reply_json")
    assert [facts[key] for key in keys] == [was_json] * 3
    assert_private(result)


@pytest.mark.parametrize(
    "step",
    ["POST /api-post-2fa-send-code", "POST /store/address-confirm-existing"],
)
@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (page(LOGIN_FORM), Outcome.REFUSED),
        (redirect("/auth/login"), Outcome.REFUSED),
        (httpx.Response(200, json={"success": False}), Outcome.PROVIDER_ERROR),
        (httpx.Response(200, json={"success": "false"}), Outcome.PROVIDER_ERROR),
    ],
)
def test_digi_actions_that_are_refused(
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    answer: httpx.Response,
    outcome: Outcome,
) -> None:
    prompts = typed(monkeypatch)
    server = Digi(**{step: answer})
    server.answers["GET /auth/login"] = page(LOGIN_FORM)
    result = start(digi.PROVIDER, server)
    assert result.report["result"] == outcome
    if "send-code" in step:
        assert not [p for p in prompts if "code you received" in p]
        assert "no code was sent" in result.terminal


def test_digi_no_false_code_question_on_the_home_page(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = typed(monkeypatch)
    home = (
        f'<p>Primesti un SMS</p><a href="/x?id={PHONE_HASH}">x</a>'
        '<input type="hidden" name="newsletter-mail" value="1">'
    )
    server = Digi(login=redirect("/"))
    server.answers["GET /"] = page(home)
    result = start(digi.PROVIDER, server)
    assert len(prompts) == 1
    assert result.report["facts"]["code_destinations"] == []


def test_digi_phone_code_word_beside_a_phone_field_in_a_script(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    script = f"<script>send({{phone: '{PHONE_HASH}'}})</script><a href='/x?{MAIL_HASH}'>x</a>"
    server = Digi(**{"GET /auth/2fa": page(script)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert form_of(server.requests[2])["phone"] == [PHONE_HASH]


def test_digi_spaces_in_the_typed_code(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch, code="493 817")
    server = Digi()
    assert start(digi.PROVIDER, server).code == 0
    assert form_of(server.requests[3])["code"] == [SMS_CODE]


@pytest.mark.parametrize("step", ["GET /auth/address-select", "POST /my-account/invoices/details"])
def test_digi_a_missing_page_that_is_not_needed_does_not_end_the_run(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: page("<p>404</p>", status=404)})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == "POST /my-account/invoices/details"
    facts = result.report["facts"]
    assert facts["current_rows"] == 1
    assert facts["details_failed"] == (4 if "details" in step else 0)
    assert facts["complete"] is False
    assert_private(result)


def test_digi_address_choice_without_labels(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    typed(monkeypatch)
    choice = '<input type="radio" name="address" value="987654">'
    server = Digi(**{"GET /auth/address-select": page(choice)})
    result = start(digi.PROVIDER, server)
    assert "POST /store/address-confirm-existing" in server.seen
    assert result.code == 0, result.terminal


@pytest.mark.parametrize("provider", ["digi", "vodafone"])
def test_an_error_of_the_script_keeps_what_was_learned(
    start: Start, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    def broken(*arguments: Any) -> None:
        raise KeyError("Ioana")

    if provider == "digi":
        typed(monkeypatch)
        monkeypatch.setattr(digi, "_compare", broken)
        result = start(digi.PROVIDER, Digi())
        assert result.report["facts"]["current_rows"] == 1
    else:
        paste(monkeypatch, TOKENS + "\r")
        monkeypatch.setattr(vodafone, "_read_bill", broken)
        result = start(vodafone.PROVIDER, Vodafone())
        assert result.report["facts"]["billing_accounts"] == 2
    assert (result.code, result.report["result"]) == (1, Outcome.NOT_UNDERSTOOD)
    assert "KeyError" in result.terminal
    assert_private(result)


# --- Vodafone ---


@pytest.mark.parametrize(
    ("answer", "outcome", "bills"),
    [
        (httpx.Response(200, json=None), "ok", 0),
        (httpx.Response(200, content=b""), "ok", 0),
        (httpx.Response(204), "ok", 0),
        (httpx.Response(404, json={"message": "Ioana"}), "http error", None),
        (httpx.Response(404, html="<html><body>Ioana</body></html>"), "http error", None),
        (httpx.Response(400, json={"error": True}), "provider reported an error", None),
        (httpx.Response(200, json={"bills": []}), "answer not understood", None),
        (httpx.Response(200, content=b"Ioana"), "answer not understood", None),
    ],
)
def test_vodafone_one_account_does_not_end_the_run(
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
    answer: httpx.Response,
    outcome: str,
    bills: int | None,
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(**{f"customerBill{BAN_1}": answer})
    result = start(vodafone.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert server.seen[-1] == f"customerBill{BAN_2}"
    facts = result.report["facts"]
    assert facts["accounts"][0] == {"found_in": "both", "outcome": outcome, "bills": bills}
    assert facts["accounts"][1]["bills"] == 2
    assert_private(result)


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (httpx.Response(429, json={}), Outcome.TOO_MANY),
        (httpx.Response(500, json={}), Outcome.HTTP_ERROR),
        (httpx.Response(503, html="<html></html>"), Outcome.WEB_PAGE),
        (html(IMPERVA, 404), Outcome.BOT_PROTECTION),
    ],
)
def test_vodafone_what_still_ends_the_run(
    start: Start, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response, outcome: Outcome
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(**{f"customerBill{BAN_1}": answer})
    result = start(vodafone.PROVIDER, server)
    assert server.seen[-1] == f"customerBill{BAN_1}"
    assert result.report["result"] == outcome


@pytest.mark.parametrize("name", ["contact-roles", "userinfo"])
@pytest.mark.parametrize("status", [403, 404])
def test_vodafone_one_source_of_accounts_is_enough(
    start: Start, monkeypatch: pytest.MonkeyPatch, name: str, status: int
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(**{name: httpx.Response(status, json={"message": "Ioana"})})
    result = start(vodafone.PROVIDER, server)
    facts = result.report["facts"]
    assert f"customerBill{BAN_1}" in server.seen
    assert facts["accounts"][0]["bills"] == 2
    assert facts["billing_accounts"] == (1 if name == "contact-roles" else 2)
    assert facts["complete"] is False
    assert_private(result)


@pytest.mark.parametrize("status", [{"code": "Ioana"}, ["Ioana"], None, 7, True])
def test_vodafone_a_status_that_is_not_text(
    start: Start, monkeypatch: pytest.MonkeyPatch, status: Any
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone()
    server.bills[BAN_1] = [vf_bill("paid", 0) | {"paymentStatus": status}]
    result = start(vodafone.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert "left_out" not in result.report["facts"]
    assert_private(result)


def test_vodafone_a_number_that_is_also_received_drops_only_that_fact(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone()
    server.bills[BAN_1] = [vf_bill("paid", 0) | {"billNo": "1440"}]
    result = start(vodafone.PROVIDER, server)
    facts = result.report["facts"]
    assert facts["left_out"] == ["refresh_token_minutes"]
    assert facts["access_token_minutes"] == 30
    assert result.report["shapes"]


def test_vodafone_a_renewal_without_a_new_refresh_token_still_reads(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    server = Vodafone(shopcbuweb=httpx.Response(200, json={"accessToken": VF_ACCESS_2}))
    result = start(vodafone.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["renewal_returned_refresh_token"] is False
    assert result.report["facts"]["accounts_read"] == 2
    assert_private(result)


def test_vodafone_control_characters_in_the_paste_are_ignored(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    paste(monkeypatch, "\x16" + TOKENS[:5] + "\x16\x00" + TOKENS[5:] + "\x16\r")
    server = Vodafone()
    assert start(vodafone.PROVIDER, server).code == 0
    assert json.loads(server.requests[0].content) == json.loads(TOKENS)


def test_vodafone_an_error_while_waiting_does_not_deny_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    paste(monkeypatch, TOKENS + "\r")

    async def pause(seconds: float) -> None:
        if seconds > 1:
            raise RuntimeError("Ioana")

    transport = httpx.MockTransport(Vodafone())
    code = run(vodafone.with_how_long(), transport=transport, pause=pause, folder=tmp_path)
    out = capfd.readouterr().out
    assert code == 1
    assert len(list(tmp_path.iterdir())) == 1
    assert "RuntimeError" in out and "The result file stays" in out
    assert "No result was written" not in out and "Ioana" not in out


@pytest.mark.parametrize(
    "step",
    [
        "POST /api-post-2fa-send-code",
        "GET /my-account/invoices",
        "POST /my-account/invoices/details",
    ],
)
def test_digi_an_expected_page_with_a_hidden_sign_in_box_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    typed(monkeypatch)
    server = Digi()
    box = '<div hidden><input type="password" name="signin-input-password"></div>'

    def handler(request: httpx.Request) -> httpx.Response:
        answer = server(request)
        if f"{request.method} {request.url.path}" != step:
            return answer
        content = TWO_FA if "send-code" in step else answer.text
        return httpx.Response(200, html=content + box)

    result = start(digi.PROVIDER, handler)
    assert result.code == 0, result.terminal


def test_a_large_deeply_nested_reply_is_judged_quickly() -> None:
    reply: object = ["x" * 1000] * 4000
    for _ in range(500):
        reply = {"data": reply}
    started = time.perf_counter()
    assert not common.reply_asks_captcha(reply)
    assert time.perf_counter() - started < 5


# --- A captcha notice is not a request to solve one ---

NOTICE = "<footer>Site protejat de reCAPTCHA</footer>"
BADGE = (
    '<script src="https://www.google.com/recaptcha/api.js"></script>'
    '<div class="grecaptcha-badge" data-style="bottomright"></div>'
    '<div class="g-recaptcha" data-sitekey="6Lc" data-size="invisible"></div>'
    '<input type="hidden" name="recaptcha_token" value="">'
    '<button class="g-recaptcha" data-sitekey="6Lc" data-callback="go">Trimite</button>'
)
OWN_LINK = '<header><a href="/my-account">Contul meu</a></header>'


@pytest.mark.parametrize("extra", [NOTICE, BADGE, BADGE + NOTICE], ids=["notice", "badge", "both"])
@pytest.mark.parametrize("where", ["home", "address", "missing"])
def test_digi_a_captcha_notice_on_its_own_pages_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch, where: str, extra: str
) -> None:
    typed(monkeypatch)
    status = 404 if where == "missing" else 200
    plain = page(OWN_LINK + "<p>Ioana</p>" + extra, status=status)
    if where == "home":
        server = Digi(login=redirect("/"))
        server.answers["GET /"] = plain
    else:
        server = Digi(**{"GET /auth/address-select": plain})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == "POST /my-account/invoices/details", result.terminal
    assert result.report["result"] == Outcome.OK
    assert result.report["facts"]["captcha_asked"] is False
    assert_private(result)


def test_digi_an_invisible_captcha_alone_is_no_request(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/address-select": page(BADGE)})
    assert start(digi.PROVIDER, server).code == 0


@pytest.mark.parametrize(
    "body",
    [NOTICE, "<h1>Please solve the captcha</h1><a href='https://evil.example/my-account'>x</a>"],
)
def test_digi_the_word_on_a_page_without_a_sign_of_the_site_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/address-select": page(body)})
    result = start(digi.PROVIDER, server)
    assert result.report["result"] == Outcome.BOT_PROTECTION


ACTIONS = [
    "POST /auth/login",
    "POST /api-post-2fa-send-code",
    "POST /api-post-2fa-validate-code",
    "POST /store/address-confirm-existing",
]


@pytest.mark.parametrize("step", ACTIONS)
@pytest.mark.parametrize(
    "reply",
    [
        {"error": "captcha_required"},
        {"captcha": True},
        {"success": False, "message": "Rezolva reCAPTCHA"},
        {"data": [{"showCaptcha": 1}], "success": True},
        {"errors": ["Captcha invalid"]},
        "captcha",
    ],
)
def test_digi_a_reply_that_asks_for_a_captcha(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str, reply: Any
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: httpx.Response(200, json=reply)})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == step
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert result.report["facts"]["captcha_asked"] is True
    assert_private(result)


@pytest.mark.parametrize("step", ACTIONS[1:])
def test_digi_a_reply_that_says_no_captcha_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    typed(monkeypatch)
    reply = {"captcha": False, "recaptcha": "false", "success": True}
    server = Digi(**{step: httpx.Response(200, json=reply)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal


@pytest.mark.parametrize("body", ["false", "0", '"false"', '"0"'])
@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        (ACTIONS[1], Outcome.PROVIDER_ERROR),
        (ACTIONS[2], Outcome.CODE_REFUSED),
        (ACTIONS[3], Outcome.PROVIDER_ERROR),
    ],
)
def test_digi_a_bare_false_is_a_refusal(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str, outcome: Outcome, body: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: httpx.Response(200, content=body.encode())})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == step
    assert result.report["result"] == outcome


@pytest.mark.parametrize(
    "details",
    [
        "<h2>Factura DGI700800 din data de 15-12-2026</h2>",
        "<div><span>Total</span><span>1.147,78 LEI</span></div>",
    ],
    ids=["title", "total"],
)
def test_digi_details_with_only_a_title_or_a_total(
    start: Start, monkeypatch: pytest.MonkeyPatch, details: str
) -> None:
    typed(monkeypatch)
    server = Digi(details=httpx.Response(200, html=details))
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["details_current"]["checked"] == 1
    assert_private(result)


@pytest.mark.parametrize(
    ("refused", "stops_at"),
    [
        (["userinfo", "customerBill1", "customerBill2"], "customerBill2"),
        (["customerBill1", "customerBill2", "customerBill3"], "customerBill3"),
    ],
)
def test_vodafone_stops_at_the_third_refusal(
    start: Start, monkeypatch: pytest.MonkeyPatch, refused: list[str], stops_at: str
) -> None:
    paste(monkeypatch, TOKENS + "\r")
    accounts = ["300400501", "300400502", "300400503", "300400504"]
    names = {f"customerBill{n}": f"customerBill{ban}" for n, ban in enumerate(accounts, 1)}
    roles = [{"entityClass": "Ban", "entityId": ban} for ban in accounts]
    no = httpx.Response(403, json={})
    server = Vodafone(**{names.get(name, name): no for name in refused})
    server.answers["contact-roles"] = httpx.Response(200, json=roles)
    server.bills = {ban: [] for ban in (BAN_1, *accounts)}
    result = start(vodafone.PROVIDER, server)
    assert server.seen[-1] == names[stops_at]
    assert result.report["result"] == Outcome.REFUSED
    outcomes = [account["outcome"] for account in result.report["facts"]["accounts"]]
    assert outcomes[-1] == "refused"


def test_digi_marked_details_with_a_title_go_on(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    details = "<h2>Factura DGI700800 din data de 15-12-2026</h2>" + MARK
    result = start(digi.PROVIDER, Digi(details=httpx.Response(200, html=details)))
    assert result.code == 0, result.terminal


BASKET = "<header><div><span>Total</span><span>0 LEI</span></div></header>"


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ('<div class="g-recaptcha" data-sitekey="6Lc"></div>', Outcome.BOT_PROTECTION),
        (MARK, Outcome.BOT_PROTECTION),
        (LOGIN_FORM, Outcome.REFUSED),
    ],
    ids=["captcha", "mark", "sign-in"],
)
def test_digi_a_total_does_not_make_a_page_bill_details(
    start: Start, monkeypatch: pytest.MonkeyPatch, body: str, outcome: Outcome
) -> None:
    typed(monkeypatch)
    server = Digi(details=page(OWN_LINK + BASKET + body))
    result = start(digi.PROVIDER, server)
    assert server.seen.count("POST /my-account/invoices/details") == 1
    assert result.report["result"] == outcome
    assert result.report["facts"]["details_current"]["checked"] == 0
    assert_private(result)


def bare(body: str) -> httpx.Response:
    """A page without the captcha script that the other invented pages carry."""
    return httpx.Response(200, html=f"<!DOCTYPE html><html><body>{body}</body></html>")


@pytest.mark.parametrize(
    "extra",
    [
        CAPTCHA_SCRIPT,
        BADGE,
        '<input type="hidden" name="recaptcha_token" value="">',
        '<button class="g-recaptcha" data-sitekey="6Lc">Intra</button>',
        "<script>grecaptcha.execute()</script>",
    ],
    ids=["script", "badge", "hidden", "button", "inline"],
)
def test_digi_refused_login_beside_an_invisible_captcha(
    start: Start, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    typed(monkeypatch)
    server = Digi(login=bare(LOGIN_FORM + extra))
    result = start(digi.PROVIDER, server)
    assert result.report["result"] == Outcome.LOGIN_REFUSED
    assert result.report["facts"]["captcha_asked"] is False
    assert result.report["facts"]["invisible_captcha_seen"] is True
    said = " ".join(result.terminal.split())
    assert "may be due to it" in said
    assert "Do not run this script again" in said
    assert "check the email and password" not in said
    assert_private(result)


def test_digi_refused_login_without_any_captcha(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    typed(monkeypatch)
    plain = '<script src="/app.js"></script><input type="hidden" name="csrf" value="x">'
    result = start(digi.PROVIDER, Digi(login=bare(LOGIN_FORM + plain)))
    assert result.report["facts"]["invisible_captcha_seen"] is False
    said = " ".join(result.terminal.split())
    assert "check the email and password" in said
    assert "may be due to it" not in said


@pytest.mark.parametrize(
    "element",
    [
        '<img src="/captcha.php">',
        '<img id="Captcha_image" src="/a.png">',
        '<input type="text" class="form-captcha">',
        '<input type="text" id="captcha">',
        '<iframe name="x" id="captcha-frame"></iframe>',
        '<frame src="/CAPTCHA">',
    ],
)
def test_digi_a_captcha_element_on_an_unexpected_page_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch, element: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/address-select": page(OWN_LINK + element)})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == "GET /auth/address-select"
    assert result.report["result"] == Outcome.BOT_PROTECTION
    assert result.report["facts"]["captcha_asked"] is True


@pytest.mark.parametrize(
    "element",
    [
        '<input type="hidden" id="captcha-token">',
        '<img class="grecaptcha-badge captcha" src="/a.png">',
        '<iframe src="https://www.google.com/recaptcha/api2/anchor?size=invisible"></iframe>',
        '<div class="captcha-note">Gata</div>',
    ],
)
def test_digi_an_invisible_captcha_element_is_no_request(
    start: Start, monkeypatch: pytest.MonkeyPatch, element: str
) -> None:
    typed(monkeypatch)
    server = Digi(**{"GET /auth/address-select": page(OWN_LINK + element)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal


@pytest.mark.parametrize("step", ACTIONS[1:])
@pytest.mark.parametrize(
    "reply",
    [
        {"success": True, "message": "protected by reCAPTCHA"},
        {"success": True, "recaptchaSiteKey": "6Lc-site-key"},
        {"success": True, "captcha": {"required": False}},
        {"success": "true", "captchaProvider": "google", "errors": ["captcha"]},
    ],
)
def test_digi_a_successful_reply_that_only_mentions_a_captcha_goes_on(
    start: Start, monkeypatch: pytest.MonkeyPatch, step: str, reply: Any
) -> None:
    typed(monkeypatch)
    server = Digi(**{step: httpx.Response(200, json=reply)})
    result = start(digi.PROVIDER, server)
    assert result.code == 0, result.terminal
    assert result.report["facts"]["captcha_asked"] is False


@pytest.mark.parametrize(
    "reply",
    [
        {"success": True, "captcha": True},
        {"success": True, "captchaRequired": 1},
        {"success": True, "data": [{"showCaptcha": "true"}]},
    ],
)
def test_digi_a_successful_reply_with_a_captcha_switch_stops(
    start: Start, monkeypatch: pytest.MonkeyPatch, reply: Any
) -> None:
    typed(monkeypatch)
    server = Digi(**{ACTIONS[1]: httpx.Response(200, json=reply)})
    result = start(digi.PROVIDER, server)
    assert server.seen[-1] == ACTIONS[1]
    assert result.report["result"] == Outcome.BOT_PROTECTION
