"""The check of two Vodafone services side by side, on invented answers only."""

import asyncio
import base64
import contextlib
import json
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import vodafone
import vodafone_two
from common import Pause


def jwt(name: str) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"sub": name}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{claims}.{'c2lnbmF0dXJl' * 4}"


PASTED = {
    service: {
        "accessToken": jwt(f"access-{service}"),
        "refreshToken": f"pasted-refresh-{service}-qz",
    }
    for service in (1, 2)
}
ACCOUNTS = {1: "581000417", 2: "581000928"}
BILL_IDS = {1: ["900000131", "900000132"], 2: ["900000273", "900000274"]}
OTHER_NUMBER = "662000359"
NAME = "Ioana Ștefănescu"
AMOUNTS = ["73.19", "51.46", "38.07"]


def money(value: float) -> dict[str, Any]:
    return {"value": value, "unit": "lei"}


def entry(balance: float) -> dict[str, Any]:
    return {"amount": money(balance), "validFor": {"startDateTime": "2026-11-04T00:00:00+02:00"}}


def bill(number: str, day: str, due: float, left: float, balance: float) -> dict[str, Any]:
    return {
        "id": number,
        "billNo": f"VDF {number}",
        "billDate": f"{day}T00:00:00+02:00",
        "paymentDueDate": f"{day}T00:00:00+02:00",
        "nextBillDate": f"{day}T00:00:00+02:00",
        "amountDue": money(due),
        "leftToPay": money(left),
        "taxExcludedAmount": money(22.24),
        "taxItem": [{"taxCategory": NAME, "taxAmount": money(22.24)}],
        "paymentStatus": "PARTIALLY_PAID",
        "financialAccount": {"id": "771000" + number[-3:-1], "accountBalance": [entry(balance)]},
        "billDocument": [{"attachmentType": NAME, "mimeType": "application/pdf"}],
    }


def userinfo(account: str) -> dict[str, Any]:
    return {
        "sub": "ioana",
        "name": NAME,
        "vfOdsBan": account,
        "phoneNumber": "40700000123",
        "attributes": {"firstname": "Ioana", "cnp": "2900000000017", "emailHash": NAME},
        "vtvSelectedEntityId": "662000444",
        "vtvSelectedEntityClass": "Subscriber",
    }


def role(entity_class: str, entity: str, number: Any = None) -> dict[str, Any]:
    found: dict[str, Any] = {
        "roleName": NAME,
        "roleType": "Explicit",
        "entityId": entity,
        "entityClass": entity_class,
        "parentEntityType": "Customer",
        "parentEntityId": "662000555",
        "customer": {"customerId": "662000666", "crmCustomerSegment": NAME},
    }
    if number is not None:
        found["ban"] = {"crmBanFaId": number, "crmBanBaId": "662000888"}
    return found


def bills_of(service: int) -> list[dict[str, Any]]:
    older, newer = BILL_IDS[service]
    # The older bill comes first: the newest is found by its date.
    return [
        bill(older, "2026-10-03", 51.46, 51.46, 73.19),
        bill(newer, "2026-11-03", 73.19, 73.19, 73.19),
    ]


ROLES = [
    role("Ban", "662000771", ACCOUNTS[1]),
    role("BAN", OTHER_NUMBER, int(ACCOUNTS[2])),
    role("ban", "662000772", NAME),
    role("Customer", "662000773"),
]


class Server:
    """Two sessions, each on its own billing account, with tokens that work once."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.requests: list[httpx.Request] = []
        self.refresh = {tokens["refreshToken"]: s for s, tokens in PASTED.items()}
        self.access: dict[str, int] = {}
        self.renewals = {1: 0, 2: 0}
        self.issued: list[str] = []
        # What goes wrong: (operation, service) from which renewal on, and the answer.
        self.broken: dict[tuple[str, int], tuple[int, httpx.Response]] = {}
        self.jumps: dict[int, int] = {}  # service: from this renewal on it is the other one
        self.accounts = dict(ACCOUNTS)
        self.bills = {service: bills_of(service) for service in (1, 2)}
        self.roles: Any = ROLES

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.url.scheme, request.url.host) == ("https", "authprime.vodafone.ro")
        name = request.url.path.rpartition("/")[2]
        self.requests.append(request)
        if name == "shopcbuweb":
            return self.renew(json.loads(request.content))
        service = self.access[request.headers["authorization"].removeprefix("Bearer ")]
        self.seen.append(f"{name} {service}")
        broken = self.broken.get((name, service))
        if broken and self.renewals[service] >= broken[0]:
            return broken[1]
        if self.renewals[service] >= self.jumps.get(service, 99):
            service = 3 - service
        if name == "userinfo":
            answer: Any = userinfo(self.accounts[service])
        elif name == "contact-roles":
            answer = self.roles
        else:
            answer = self.bills[service]
        return httpx.Response(200, json=answer)

    def renew(self, sent: dict[str, str]) -> httpx.Response:
        assert set(sent) == {"accessToken", "refreshToken"}
        service = self.refresh.pop(sent["refreshToken"])  # a second use would fail here
        self.seen.append(f"renew {service}")
        self.renewals[service] += 1
        broken = self.broken.get(("renew", service))
        if broken and self.renewals[service] >= broken[0]:
            return broken[1]
        number = self.renewals[service]
        access, refresh = jwt(f"renewed-{service}-{number}"), f"renewed-refresh-{service}-{number}"
        self.access[access] = service
        self.refresh[refresh] = service
        self.issued += [access, refresh]
        return httpx.Response(200, json={"accessToken": access, "refreshToken": refresh})


REFUSED = httpx.Response(401, json={"message": NAME})


@dataclass
class Result:
    code: int
    files: list[str]
    terminal: str
    waits: list[float]

    @property
    def text(self) -> str:
        return self.files[-1]

    @property
    def facts(self) -> Any:
        return json.loads(self.text)["facts"]

    @property
    def pairs(self) -> Any:
        return self.facts["pairs"]

    @property
    def last_line(self) -> str:
        return self.terminal.strip().splitlines()[-1]


@dataclass
class Start:
    monkeypatch: pytest.MonkeyPatch
    folder: Path
    capfd: pytest.CaptureFixture[str]

    def __call__(
        self,
        server: Any,
        *,
        how_long: bool = False,
        pasted: str | None = None,
        pause: Pause | None = None,
    ) -> Result:
        keys = list(pasted or f"{json.dumps(PASTED[1])}\r{json.dumps(PASTED[2])}\r\r")

        @contextlib.contextmanager
        def keyboard() -> Any:
            yield lambda: keys.pop(0) if keys else "\x04"

        self.monkeypatch.setattr(vodafone, "keys", keyboard)
        self.monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("shown input"))
        waits: list[float] = []

        async def count(seconds: float) -> None:
            waits.append(seconds)

        code = vodafone_two.main(
            how_long=how_long,
            transport=httpx.MockTransport(server),
            pause=pause or count,
            folder=self.folder,
        )
        paths = sorted(self.folder.glob("*"), key=lambda path: (len(path.name), path.name))
        out, err = self.capfd.readouterr()
        assert err == ""
        result = Result(code, [path.read_text("utf-8") for path in paths], out, waits)
        assert_private(result, server)
        return result


@pytest.fixture
def start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> Start:
    return Start(monkeypatch, tmp_path / "out", capfd)


def assert_private(result: Result, server: Any) -> None:
    secrets = [value for tokens in PASTED.values() for value in tokens.values()]
    secrets += getattr(server, "issued", [])
    secrets += [*ACCOUNTS.values(), *BILL_IDS[1], *BILL_IDS[2], OTHER_NUMBER]
    secrets += ["662000771", "77100013", "77100027", NAME, "Ioana", *AMOUNTS]
    secrets += ["662000444", "662000555", "662000666", "662000888", "40700000123"]
    secrets += ["2026-10-03", "2026-11-03"]
    for place in [*result.files, result.terminal]:
        for secret in secrets:
            assert secret.casefold() not in place.casefold()


ROUNDS = [
    "renew 1", "userinfo 1", "contact-roles 1", "customerBill 1",
    "renew 2", "userinfo 2", "customerBill 2",
    "renew 1", "userinfo 1",
    "renew 2", "userinfo 2",
]  # fmt: skip
SIDE_BY_SIDE = "Both services can be read side by side."
NOT_CONCLUSIVE = (
    "A refusal at the first renewal is not conclusive: the tokens may have been copied wrongly "
    "or renewed by the open tab."
)


def renewal(same: bool | None, pause_hours: int = 0) -> dict[str, Any]:
    return {
        "pause_hours": pause_hours,
        "outcome": "ok",
        "new_refresh_token": True,
        "same_billing_account": same,
    }


def test_both_pairs_work(start: Start) -> None:
    server = Server()
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.seen == ROUNDS
    assert result.waits == [1.0] * 10
    assert result.last_line == SIDE_BY_SIDE
    pair = {
        "renewals": [renewal(None), renewal(True)],
        "stopped": None,
        "bills": {
            "outcome": "ok",
            "count": 2,
            "left_is_smaller_of_due_and_balance": 2,
            "left_is_something_else": 0,
            "left_due_or_balance_unclear": 0,
            "balance_against_newest_bill": "equal",
            "same_financial_account": True,
            "units": ["lei"],
        },
        "billing_account_in_contact_roles": True,
        "longest_pause_hours": None,
        "read_after_waiting": None,
        "same_billing_account_after_waiting": None,
    }
    assert result.facts == {
        "complete": True,
        "ended_early": None,
        "waiting_ended": None,
        "billing_accounts_differ": True,
        "bill_ids_in_common": "none",
        "ban_roles": 3,
        "ban_roles_with_number": 2,
        "pairs": [{"service": 1, **pair}, {"service": 2, **pair}],
    }
    report = json.loads(result.text)
    assert report["shapes"] == {}
    assert len(result.files) == 1
    bills = [r for r in server.requests if r.url.path.endswith("customerBill")]
    assert [r.url.params["banId"] for r in bills] == [ACCOUNTS[1], ACCOUNTS[2]]


def test_the_owner_is_asked_twice_and_then_to_close_the_tab(start: Start) -> None:
    result = start(Server())
    first = result.terminal.index("service 1 selected")
    second = result.terminal.index("service 2 selected")
    enter = result.terminal.index("press Enter to start")
    assert first < second < enter < result.terminal.index("Asking the provider")


def test_nothing_is_sent_before_the_last_enter(start: Start) -> None:
    server = Server()
    pasted = f"{json.dumps(PASTED[1])}\r{json.dumps(PASTED[2])}\r\x03"
    result = start(server, pasted=pasted)
    assert (result.code, server.requests, result.files) == (130, [], [])


@pytest.mark.parametrize("same", [("accessToken", "refreshToken"), ("refreshToken",)])
def test_the_same_service_pasted_twice(start: Start, same: tuple[str, ...]) -> None:
    server = Server()
    second = PASTED[2] | {name: PASTED[1][name] for name in same}
    result = start(server, pasted=f"{json.dumps(PASTED[1])}\r{json.dumps(second)}\r\r")
    assert (result.code, server.requests, result.files) == (1, [], [])
    assert "same pair twice" in result.terminal
    assert "Sign in separately for each service" in result.terminal
    assert "start the script again" in result.terminal
    assert "Nothing was sent." in result.terminal


@pytest.mark.parametrize("before", ["", f"{json.dumps(PASTED[1])}\r"])
def test_other_text_is_asked_for_again_three_times(start: Start, before: str) -> None:
    server = Server()
    result = start(server, pasted=before + "nonsense\r" * 3 + json.dumps(PASTED[2]))
    assert (result.code, server.requests, result.files) == (1, [], [])
    assert result.terminal.count("That is not the text") == 3
    assert "Nothing was sent." in result.terminal


def test_a_bad_paste_can_be_repeated(start: Start) -> None:
    server = Server()
    one, two = json.dumps(PASTED[1]), json.dumps(PASTED[2])
    result = start(server, pasted=f"nonsense\r{one}\rnonsense\rnonsense\r{two}\r\r")
    assert result.code == 0, result.terminal
    assert server.seen == ROUNDS


def test_pair_1_refused_at_once(start: Start) -> None:
    server = Server()
    server.broken["renew", 1] = (1, REFUSED)
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.seen == ["renew 1", "renew 2", "userinfo 2", "customerBill 2", *ROUNDS[-2:]]
    first, second = result.pairs
    assert first["stopped"] == {
        "at": "token renewal",
        "outcome": "login refused",
        "renewal": 1,
        "pause_hours": 0,
    }
    assert first["bills"] is None
    assert second["stopped"] is None
    assert second["bills"]["count"] == 2
    assert result.facts["complete"] is False
    assert result.facts["billing_accounts_differ"] is None
    assert result.last_line == (
        f"Service 1 stopped working at its first renewal (login refused). {NOT_CONCLUSIVE} "
        "Not answered: what the contact roles list; see the file."
    )


def test_pair_1_refused_at_its_second_renewal(start: Start) -> None:
    server = Server()
    server.broken["renew", 1] = (2, REFUSED)
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.seen == [*ROUNDS[:8], *ROUNDS[-2:]]
    first, second = result.pairs
    assert [r["outcome"] for r in first["renewals"]] == ["ok", "login refused"]
    assert first["stopped"]["renewal"] == 2
    assert first["bills"]["count"] == 2
    assert second["renewals"][1] == renewal(True)
    assert result.last_line == "Service 1 stopped working at its second renewal (login refused)."


def test_both_pairs_refused(start: Start) -> None:
    server = Server()
    server.broken = {("renew", 1): (1, REFUSED), ("renew", 2): (1, REFUSED)}
    result = start(server)
    assert server.seen == ["renew 1", "renew 2"]
    assert result.last_line == (
        "Service 1 stopped working at its first renewal (login refused) and service 2 stopped "
        f"working at its first renewal (login refused). {NOT_CONCLUSIVE}"
    )


@pytest.mark.parametrize("service", [1, 2])
def test_a_pair_that_jumps_to_the_other_service(start: Start, service: int) -> None:
    server = Server()
    server.jumps[service] = 2
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.seen == ROUNDS
    assert result.pairs[service - 1]["renewals"][1] == renewal(False)
    assert result.pairs[2 - service]["renewals"][1] == renewal(True)
    assert result.last_line.startswith(f"Service {service} moved to another billing account")


def test_both_pairs_on_the_same_account(start: Start) -> None:
    server = Server()
    server.accounts[2] = ACCOUNTS[1]
    server.bills[2] = bills_of(1)
    result = start(server)
    assert result.facts["billing_accounts_differ"] is False
    assert result.facts["bill_ids_in_common"] == "all"
    assert result.last_line == (
        "Both pairs answer for the same billing account: either the same service was selected "
        "for both copies, or one pair moved to the other. So two services were not read side "
        "by side."
    )


def test_some_bills_in_common_and_other_amounts(start: Start) -> None:
    server = Server()
    server.bills[2] = [
        bill(BILL_IDS[1][0], "2026-10-03", 51.46, 38.07, 38.07),
        bill(BILL_IDS[2][0], "2026-11-03", 73.19, 51.46, 38.07),
    ]
    server.bills[2][1]["financialAccount"]["id"] = server.bills[2][0]["financialAccount"]["id"]
    server.bills[2][0]["amountDue"]["unit"] = "EUR"
    server.bills[2][0]["leftToPay"]["unit"] = "Ron"
    server.bills[2][1]["amountDue"].pop("unit")
    server.bills[2][1]["leftToPay"]["unit"] = NAME
    result = start(server)
    assert result.facts["bill_ids_in_common"] == "some"
    bills = result.pairs[1]["bills"]
    assert bills["left_is_smaller_of_due_and_balance"] == 1
    assert bills["left_is_something_else"] == 1
    assert bills["balance_against_newest_bill"] == "below"
    assert bills["same_financial_account"] is True
    assert bills["units"] == ["eur", "missing", "other", "ron"]


def test_bills_of_an_unexpected_form_do_not_lose_the_rest(start: Start) -> None:
    server = Server()
    odd: Any = [{"id": BILL_IDS[1][0], "billDate": NAME, "amountDue": NAME}, "text"]
    server.bills[1] = odd
    server.bills[2][1]["financialAccount"]["accountBalance"] = [entry(90)]
    server.roles = {"unexpected": NAME}
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.seen == ROUNDS
    first, second = result.pairs
    assert first["bills"]["count"] == 1
    assert first["bills"]["left_due_or_balance_unclear"] == 1
    assert first["bills"]["balance_against_newest_bill"] is None
    assert first["bills"]["same_financial_account"] is None
    assert second["bills"]["balance_against_newest_bill"] == "above"
    assert result.facts["ban_roles"] == 0
    assert result.last_line == (
        f"{SIDE_BY_SIDE} Not answered: how the balance relates to the bills, whether the bills "
        "share a financial account; see the file."
    )


@pytest.mark.parametrize(
    "answer", [httpx.Response(403, json={}), httpx.Response(500, json={"message": NAME})]
)
def test_refused_contact_roles_cost_only_that_part(start: Start, answer: httpx.Response) -> None:
    server = Server()
    server.broken["contact-roles", 1] = (1, answer)
    result = start(server)
    assert server.seen == ROUNDS
    assert result.facts["ban_roles"] is None
    assert result.pairs[0]["billing_account_in_contact_roles"] is None
    assert (
        result.last_line
        == f"{SIDE_BY_SIDE} Not answered: what the contact roles list; see the file."
    )


@pytest.mark.parametrize(
    "answer", [httpx.Response(500, json={}), httpx.Response(200, json={"message": NAME})]
)
def test_bills_that_cannot_be_read(start: Start, answer: httpx.Response) -> None:
    server = Server()
    server.broken["customerBill", 1] = (1, answer)
    result = start(server)
    assert server.seen == ROUNDS
    assert result.pairs[0]["bills"]["outcome"] != "ok"
    assert result.pairs[0]["bills"]["count"] is None
    assert result.facts["complete"] is False
    assert result.last_line.startswith("It is not clear whether both services")


@pytest.mark.parametrize(
    ("name", "answer"),
    [("userinfo", httpx.Response(403, json={})), ("contact-roles", REFUSED)],
)
def test_a_session_refused_after_renewal(start: Start, name: str, answer: httpx.Response) -> None:
    server = Server()
    server.broken[name, 1] = (1, answer)
    result = start(server)
    assert server.seen[-5:] == ["renew 2", "userinfo 2", "customerBill 2", *ROUNDS[-2:]]
    assert server.renewals == {1: 1, 2: 2}
    assert result.pairs[0]["stopped"]["at"] == name.replace("-", " ")
    assert result.last_line.startswith("Service 1 stopped working")


def test_bot_protection_stops_everything_and_keeps_what_was_learned(start: Start) -> None:
    server = Server()
    server.broken["userinfo", 2] = (1, httpx.Response(403, text="Incapsula incident ID: 1"))
    result = start(server)
    assert result.code == 1
    assert server.seen[-1] == "userinfo 2"
    assert result.facts["ended_early"] == "bot protection"
    assert result.pairs[0]["bills"]["count"] == 2
    assert result.pairs[1]["stopped"] is None
    assert result.last_line.startswith("The run ended early (bot protection)")


def hours_waited(result: Result) -> list[float]:
    return [seconds / 3600 for seconds in result.waits if seconds > 1]


def test_how_long_with_both_pairs(start: Start) -> None:
    server = Server()
    result = start(server, how_long=True)
    assert result.code == 0, result.terminal
    assert hours_waited(result) == [1, 2, 4, 8]
    assert server.seen == [*ROUNDS, *["renew 1", "renew 2"] * 4, "userinfo 1", "userinfo 2"]
    # The first file is written before the waiting, the second one after it.
    assert len(result.files) == 2
    assert json.loads(result.files[0])["facts"]["pairs"][0]["longest_pause_hours"] is None
    for pair in result.pairs:
        assert pair["longest_pause_hours"] == 8
        assert pair["read_after_waiting"] == "ok"
        assert pair["same_billing_account_after_waiting"] is True
        assert pair["renewals"][2] == renewal(None, 1)
    assert json.loads(result.text)["shapes"] == {}
    assert result.last_line == SIDE_BY_SIDE


def test_how_long_leaves_a_refused_pair_out(start: Start) -> None:
    server = Server()
    server.broken["renew", 1] = (4, REFUSED)  # the second renewal of the waiting
    result = start(server, how_long=True)
    assert result.code == 0, result.terminal
    assert server.renewals == {1: 4, 2: 6}
    assert server.seen[-1] == "userinfo 2"
    first, second = result.pairs
    assert (first["longest_pause_hours"], second["longest_pause_hours"]) == (1, 8)
    assert first["read_after_waiting"] is None
    assert result.last_line == (
        "Service 1 stopped working at the renewal after a pause of 2 hours (login refused)."
    )


def test_how_long_stops_waiting_when_no_pair_is_left(start: Start) -> None:
    server = Server()
    server.broken = {("renew", 1): (3, REFUSED), ("renew", 2): (3, REFUSED)}
    result = start(server, how_long=True)
    assert hours_waited(result) == [1]
    assert [pair["longest_pause_hours"] for pair in result.pairs] == [0, 0]


def test_how_long_finds_a_jump_after_the_waiting(start: Start) -> None:
    server = Server()
    server.jumps[2] = 4
    result = start(server, how_long=True)
    assert result.pairs[1]["same_billing_account_after_waiting"] is False
    assert result.last_line.startswith("Service 2 moved to another billing account")


def test_how_long_with_a_last_check_that_fails_claims_nothing(start: Start) -> None:
    server = Server()
    server.broken["userinfo", 2] = (6, httpx.Response(500, json={}))
    result = start(server, how_long=True)
    assert result.pairs[1]["read_after_waiting"] == "http error"
    assert result.last_line.startswith("It is not clear whether both services")


CUT_SHORT = "The waiting was cut short"


def test_how_long_keeps_what_was_learned_when_the_network_fails(start: Start) -> None:
    server = Server()

    def handler(request: httpx.Request) -> httpx.Response:
        if server.renewals[1] == 3 and server.renewals[2] == 3:
            raise httpx.ConnectError(NAME, request=request)
        return server(request)

    result = start(handler, how_long=True)
    assert len(result.files) == 2
    assert result.facts["waiting_ended"] == "network error"
    assert result.facts["ended_early"] is None
    assert [pair["longest_pause_hours"] for pair in result.pairs] == [1, 1]
    assert [pair["stopped"]["outcome"] for pair in result.pairs] == ["network error"] * 2
    assert result.last_line == (
        f"{SIDE_BY_SIDE} {CUT_SHORT} (network error): service 1 was tested up to a pause of "
        "1 hours and service 2 was tested up to a pause of 1 hours."
    )


def test_how_long_when_the_last_check_cannot_reach_the_server(start: Start) -> None:
    server = Server()

    def handler(request: httpx.Request) -> httpx.Response:
        if server.renewals[2] == 6 and request.url.path.endswith("userinfo"):
            raise httpx.ReadTimeout(NAME, request=request)
        return server(request)

    result = start(handler, how_long=True)
    assert result.facts["waiting_ended"] == "network error"
    assert result.last_line.startswith(f"{SIDE_BY_SIDE} {CUT_SHORT} (network error)")


def test_how_long_interrupted_keeps_both_files(start: Start) -> None:
    hours: list[float] = []

    async def pause(seconds: float) -> None:
        if seconds > 1:
            hours.append(seconds / 3600)
            if len(hours) == 2:
                signal.raise_signal(signal.SIGINT)  # as Ctrl+C does
                await asyncio.sleep(30)

    result = start(Server(), how_long=True, pause=pause)
    assert result.code == 0, result.terminal
    assert len(result.files) == 2
    assert [pair["longest_pause_hours"] for pair in result.pairs] == [1, 1]
    assert result.facts["waiting_ended"] == "stopped by you"
    assert "Stopped waiting" in result.terminal
    assert result.last_line == (
        f"{SIDE_BY_SIDE} {CUT_SHORT} (stopped by you): service 1 was tested up to a pause of "
        "1 hours and service 2 was tested up to a pause of 1 hours."
    )


def test_an_interrupted_renewal_is_not_recorded_as_done(start: Start) -> None:
    server = Server()

    async def handler(request: httpx.Request) -> httpx.Response:
        if b"renewed-refresh-1-3" in request.content:
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(30)
        return server(request)

    result = start(handler, how_long=True)
    assert result.code == 0, result.terminal
    interrupted = result.pairs[0]["renewals"][-1]
    assert (interrupted["pause_hours"], interrupted["outcome"]) == (2, None)
    assert result.pairs[0]["longest_pause_hours"] == 1


@pytest.mark.parametrize("answer", [REFUSED, httpx.Response(500, json={})])
def test_how_long_with_no_pair_left_neither_waits_nor_writes_again(
    start: Start, answer: httpx.Response
) -> None:
    server = Server()
    server.broken = {("renew", 1): (1, answer), ("renew", 2): (1, answer)}
    result = start(server, how_long=True)
    assert hours_waited(result) == []
    assert len(result.files) == 1
    assert "Now waiting" not in result.terminal


def test_the_entries_of_one_pair_never_reach_the_other(start: Start) -> None:
    """Each pair has a client of its own, so no cookie crosses over."""
    server = Server()
    sent: list[tuple[int, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        answer = server(request)
        service = int(server.seen[-1][-1])
        sent.append((service, request.headers.get("cookie", "")))
        answer = httpx.Response(answer.status_code, content=answer.content)
        answer.headers["set-cookie"] = f"session=service{service}; Path=/; Secure"
        return answer

    result = start(handler, how_long=True)
    assert result.code == 0, result.terminal
    for service, cookie in sent:
        assert cookie in ("", f"session=service{service}")
    assert {cookie for _, cookie in sent} == {"", "session=service1", "session=service2"}


def page(status: int, text: str = "Ioana") -> httpx.Response:
    return httpx.Response(status, html=f"<html><body>{text}</body></html>")


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("name", ["renew", "customerBill"])
def test_an_error_page_that_refuses_ends_one_pair(start: Start, name: str, status: int) -> None:
    server = Server()
    server.broken[name, 1] = (1, page(status))
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.renewals == {1: 1, 2: 2}
    assert result.pairs[0]["stopped"]["outcome"] in ("login refused", "refused")
    assert result.pairs[1]["bills"]["count"] == 2
    assert result.last_line.startswith("Service 1 stopped working")


@pytest.mark.parametrize("name", ["userinfo", "contact-roles", "customerBill"])
def test_a_server_error_page_on_a_read_costs_only_that_part(start: Start, name: str) -> None:
    server = Server()
    server.broken[name, 1] = (1, page(502))
    result = start(server)
    assert result.code == 0, result.terminal
    assert server.renewals == {1: 2, 2: 2}
    assert [pair["stopped"] for pair in result.pairs] == [None, None]
    assert result.pairs[1]["bills"]["count"] == 2


@pytest.mark.parametrize("name", ["userinfo", "contact-roles", "customerBill"])
def test_a_timeout_on_a_read_costs_only_that_part(start: Start, name: str) -> None:
    server = Server()

    def handler(request: httpx.Request) -> httpx.Response:
        answer = server(request)
        if server.seen[-1] == f"{name} 1":
            raise httpx.ReadTimeout(NAME, request=request)
        return answer

    result = start(handler)
    assert result.code == 0, result.terminal
    assert server.renewals == {1: 2, 2: 2}
    assert [pair["stopped"] for pair in result.pairs] == [None, None]


@pytest.mark.parametrize("failure", ["timeout", "page"])
def test_a_renewal_that_fails_ends_that_pair_and_its_tokens(start: Start, failure: str) -> None:
    server = Server()
    used: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("shopcbuweb"):
            used.append(json.loads(request.content)["refreshToken"])
            if used[-1] == PASTED[1]["refreshToken"]:
                if failure == "page":
                    return page(503)
                raise httpx.ReadTimeout(NAME, request=request)
        return server(request)

    result = start(handler, how_long=True)
    assert result.code == 0, result.terminal
    assert used.count(PASTED[1]["refreshToken"]) == 1
    assert not any("renewed-refresh-1" in token for token in used)
    assert result.pairs[0]["stopped"]["at"] == "token renewal"
    assert result.pairs[1]["longest_pause_hours"] == 8
    if failure == "timeout":
        assert result.last_line.startswith(
            "Service 1 could not be tested at its first renewal (network error)."
        )


@pytest.mark.parametrize(
    ("answer", "ended"),
    [
        (page(429), "too many requests"),
        (httpx.Response(429, json={}), "too many requests"),
        (page(403, "captcha"), "bot protection"),
        (page(200), "web page instead of data"),
    ],
)
def test_what_still_ends_everything(start: Start, answer: httpx.Response, ended: str) -> None:
    for name in ("renew", "customerBill"):
        server = Server()
        server.broken[name, 1] = (1, answer)
        result = start(server)
        assert result.code == 1
        assert server.renewals == {1: 1, 2: 0}
        assert result.facts["ended_early"] == ended
        start.folder = start.folder / "again"


@pytest.mark.parametrize("balances", [[], [entry(73.19), entry(73.19)], [{"validFor": {}}], NAME])
def test_a_balance_that_is_not_one_amount_is_unclear(start: Start, balances: Any) -> None:
    server = Server()
    for found in server.bills[1]:
        found["financialAccount"]["accountBalance"] = balances
    result = start(server)
    bills = result.pairs[0]["bills"]
    assert bills["left_due_or_balance_unclear"] == 2
    assert bills["balance_against_newest_bill"] is None
    assert result.last_line == (
        f"{SIDE_BY_SIDE} Not answered: how the balance relates to the bills; see the file."
    )


@pytest.mark.parametrize(
    ("args", "how_long"),
    [(["--two"], False), (["--two", "--how-long"], True), (["--how-long", "--two"], True)],
)
def test_the_option(monkeypatch: pytest.MonkeyPatch, args: list[str], how_long: bool) -> None:
    calls: list[bool] = []

    def two(*, how_long: bool) -> int:
        calls.append(how_long)
        return 0

    monkeypatch.setattr(vodafone_two, "main", two)
    assert vodafone.main(args) == 0
    assert calls == [how_long]


@pytest.mark.parametrize("args", [["--three"], ["--two", "--two"], ["--two", "x"]])
def test_an_unknown_option(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert vodafone.main(args) == 2
    assert "Usage" in capsys.readouterr().out


def test_without_the_option_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    providers: list[Any] = []

    def record(provider: Any) -> int:
        providers.append(provider)
        return 0

    monkeypatch.setattr(vodafone, "run", record)
    assert vodafone.main([]) == 0
    assert vodafone.main(["--how-long"]) == 0
    assert [(p.id, p.afterwards, p.rewrite) for p in providers] == [
        ("vodafone", None, None),
        ("vodafone", vodafone.how_long, None),
    ]
