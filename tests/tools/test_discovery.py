"""Full runs of both scripts against fictional answers. Nothing here reaches a network."""

import asyncio
import getpass
import json
import re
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
    def __init__(self, code: int, text: str | None, terminal: str, waits: list[float]) -> None:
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
        text = files[0].read_text("utf-8") if files else None
        if files:
            assert re.fullmatch(rf"{provider.id}-\d{{4}}-\d\d-\d\d\.json", files[0].name)
        out, err = capfd.readouterr()
        assert err == ""
        return Result(code, text, out, waits)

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
        "unmatched_bills": 1,
        "every_unmatched_bill_in_payments_by_reference": False,
        "every_unmatched_bill_in_payments_by_amount": True,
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
    assert facts["status_texts"] == ["str:text"]
    assert_private(result)


def test_ppc_facts_are_unknown_when_a_call_failed(start: Start) -> None:
    fault = httpx.Response(500, content=FAULT, headers={"content-type": "text/xml"})
    result = start(ppc.PROVIDER, Ppc(OnlinePaymentsListV2=fault))
    assert_private(result)
    facts = result.report["facts"]
    assert facts["complete"] is False
    assert facts["bills"] == 2
    assert facts["outstanding_documents"] is None
    assert facts["unmatched_bills"] is None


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
                    "contract_account": "5001234567",
                    "divisions": [
                        {"division": "gaz", "installation_number": 700801},
                        {"division": "electricitate", "pod": "RO001E100200300"},
                    ],
                }
            },
            "/myservices/v1/contracts": {
                "data": [{"holder": "Țăranu", "email": "alt.contact@example.org"}]
            },
            "/myservices/v1/invoices/ballance-details": {
                "data": {
                    "total": "1.147,78 lei",
                    "details": [
                        {
                            "contract_account": "5001234567",
                            "gaz": 1147.78,
                            "electricitate": 0,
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
        if name in self.answers:
            return self.answers[name]
        return httpx.Response(200, json=self.data[path])


def test_engie_full_run(start: Start) -> None:
    server = Engie()
    result = start(engie.PROVIDER, server)
    assert result.code == 0
    assert_private(result)
    base = "/myservices/v1"
    assert server.seen == [
        f"{base}/login",
        "/oauth/token",
        f"{base}/placesofconsumption",
        f"{base}/placesofconsumption/divisions/5007654321",
        f"{base}/contracts",
        f"{base}/invoices/ballance-details",
        f"{base}/invoices/history-only/5007654321",
    ]
    assert result.waits == [1.0] * 6
    login = parse_qs(server.requests[0].content.decode())
    assert login == {"username": [EMAIL], "password": [LOGIN_WORD]}
    assert server.requests[2].headers["authorization"] == f"Bearer {ACCESS_2}"
    balance = server.requests[5]
    assert balance.headers["content-type"].startswith("multipart/form-data")
    assert b'name="contract_account[]"' in balance.content
    assert b"5001234567" in balance.content
    params = server.requests[6].url.params
    assert params["pa"] == "CL-900100"
    assert params["startDate"] < params["endDate"]
    assert result.report["facts"] == {
        "complete": True,
        "token_refresh_worked": True,
        "refresh_returned_new_refresh_token": True,
        "locations": 1,
        "locations_checked": 1,
        "divisions": 2,
        "divisions_per_location": [2],
        "bills": 2,
        "bills_per_location": [2],
        "bills_listed_more_than_once": 0,
        "status_like_fields": ["status"],
        "remaining_like_fields": ["rest_de_plata"],
        "due_date_like_fields": ["due_date"],
        "total_like_fields": ["total"],
        "status_values": {"status": ["achitata", "neachitata"]},
        "bills_that_look_unpaid": 1,
        "bills_with_unclear_status": 0,
        "balance_equals_unpaid_bills": True,
        "gas_and_electricity_share_contract_account": True,
        "balance_splits_gas_and_electricity": True,
    }


def test_engie_falls_back_to_the_other_history(start: Start) -> None:
    server = Engie(**{"invoices/history-only": httpx.Response(404, json={"message": "Ioana"})})
    server.data["/myservices/v1/invoices/history/5007654321"] = {"data": {"invoices": []}}
    result = start(engie.PROVIDER, server)
    assert_private(result)
    assert server.seen[-1] == "/myservices/v1/invoices/history/5007654321"
    assert result.report["facts"]["bills_per_location"] == [0]


def test_engie_separate_accounts_and_unclear_bills(start: Start) -> None:
    server = Engie()
    server.data["/myservices/v1/placesofconsumption/divisions/5007654321"] = [
        {"division": "gaz", "contract_account": "5001234567"},
        {"division": "electricitate", "contract_account": "5001234568"},
    ]
    server.data["/myservices/v1/invoices/history-only/5007654321"] = [
        {"invoice_number": "INV700800", "state": "Ilfov"}
    ]
    result = start(engie.PROVIDER, server)
    assert_private(result)
    facts = result.report["facts"]
    assert facts["gas_and_electricity_share_contract_account"] is False
    assert facts["status_values"] == {"state": ["str:text"]}
    assert facts["bills_with_unclear_status"] == 1
    assert facts["balance_equals_unpaid_bills"] is None


@pytest.mark.parametrize("status", [401, 500])
def test_engie_continues_when_refresh_fails(start: Start, status: int) -> None:
    server = Engie()
    server.data["/oauth/token"] = None
    server.answers["/oauth/token"] = httpx.Response(status, json={"error": "invalid_grant"})
    result = start(engie.PROVIDER, server)
    assert server.requests[2].headers["authorization"] == f"Bearer {ACCESS}"
    facts = result.report["facts"]
    assert facts["token_refresh_worked"] is False
    assert facts["refresh_returned_new_refresh_token"] is None
    assert facts["bills"] == 2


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


def test_web_page_later_stops_the_run(start: Start) -> None:
    server = Engie(placesofconsumption=html(IMPERVA))
    result = start(engie.PROVIDER, server)
    assert len(server.seen) == 3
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
    monkeypatch.setattr(common, "shape", lambda value, keep: {"<items>": value})
    result = start(ppc.PROVIDER, Ppc())
    assert result.code == 1
    assert result.text is None
    assert "redaction check failed" in result.terminal
    assert_private(result)


@pytest.mark.parametrize("leak", ["Ștefănescu", "Client Ștefănescu", LOGIN_WORD])
def test_a_name_in_a_status_that_is_also_elsewhere(start: Start, leak: str) -> None:
    server = Engie()
    history = server.data["/myservices/v1/invoices/history-only/5007654321"]["data"]
    history[0]["customer"] = "Ștefănescu"
    history[0]["status"] = leak
    result = start(engie.PROVIDER, server)
    assert result.report["facts"]["status_values"] == {"status": ["achitata", "str:text"]}
    assert_private(result)


def test_a_status_repeated_in_a_similar_field_is_kept(start: Start) -> None:
    server = Engie()
    history = server.data["/myservices/v1/invoices/history-only/5007654321"]["data"]
    history[0]["state"] = "neachitata"
    values = start(engie.PROVIDER, server).report["facts"]["status_values"]
    assert values == {"state": ["str:text"], "status": ["achitata", "neachitata"]}


def test_a_token_in_a_status_field_is_replaced(start: Start) -> None:
    server = Engie()
    issued = "abcdefghijklmnop"
    server.data["/myservices/v1/login"]["data"]["token"] = issued
    server.data["/myservices/v1/contracts"] = {"status": issued}
    result = start(engie.PROVIDER, server)
    assert result.text is not None
    assert issued not in result.text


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
