"""Full runs of both scripts against fictional answers. Nothing here reaches a network."""

import asyncio
import getpass
import json
import re
import subprocess
import sys
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import common
import engie
import httpx
import ppc
import pytest
from common import Outcome, Provider, amount, run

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
