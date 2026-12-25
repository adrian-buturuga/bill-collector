"""A fictional provider that runs in memory, for demonstrations and tests.

The ``scenario`` field, or the end of the pasted text, chooses how it behaves. Its requests go
through the same restricted client as a real connector's, and are answered by
:class:`SimulatedProvider`.
"""

import re
from datetime import date, timedelta
from typing import Any, ClassVar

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
from bill_collector.connectors.common import believable
from bill_collector.connectors.http import parse_json, send
from bill_collector.domain.bills import BillFacts, LocationFacts, today_in_bucharest
from bill_collector.domain.money import Money

_HOST = "simulated.invalid"
_URL = f"https://{_HOST}"
_SCENARIOS = (
    "normal",
    "multi_address",
    "wrong_password",
    "expired",
    "down",
    "malformed",
    "partial",
)
_CODE = "123456"
_TARGETS = (("sms_1", "Phone ending 01"), ("sms_2", "Phone ending 02"))
_CHANNELS = (("sms", "Phone ending 01"), ("email", "o***@example.invalid"))
_ADDRESSES = (("SIM-HOME", "1 Example Street, Faketown"), ("SIM-CABIN", "2 Imaginary Lane"))
_PASTED = re.compile(r"sim-refresh\.([a-z_]+)")
_FIELDS = (
    Field("username", "connector.simulated.username", secret=False),
    Field("password", "connector.simulated.password", secret=True),
    Field(
        "scenario",
        "connector.simulated.scenario",
        secret=False,
        required=False,
        pattern="|".join(_SCENARIOS),
    ),
)


def _bill(
    number: int, due_in: int, total: int, remaining: int | None, status: str | None
) -> dict[str, Any]:
    return {
        "id": f"SIM-{number}",
        "due_in_days": due_in,
        "total": total,
        "remaining": remaining,
        "status": status,
    }


# Amounts are in bani; due dates are counted from today.
_HOME = [
    _bill(1001, -40, 11000, 0, "paid"),
    _bill(1002, 10, 12550, 12550, "unpaid"),
    _bill(1003, -10, 9900, 9900, "unpaid"),
    _bill(1004, 20, 8000, None, None),
]
_CABIN = [_bill(2001, 5, 4300, 4300, "unpaid")]
_LOCATIONS: list[dict[str, Any]] = [
    {"id": "SIM-HOME", "label": "1 Example Street, Faketown", "balance": None},
    {"id": "SIM-CABIN", "label": "2 Imaginary Lane, Nowhere", "balance": 4300},
]


class SimulatedProvider:
    """The provider's side. It counts the calls it gets.

    A token reads ``sim.<scenario>.<number>``, so a stored session survives a restart.
    """

    def __init__(self) -> None:
        """Start with no calls made and no sessions expired."""
        self.logins = 0
        self.refreshes = 0
        self.fetches = 0
        self.codes_sent = 0
        self.pasted: list[str] = []
        self._issued = 0
        self._expired_up_to = 0

    def expire_sessions(self) -> None:
        """Make every token issued so far invalid."""
        self._expired_up_to = self._issued

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request."""
        path = request.url.path
        if path == "/login":
            self.logins += 1
            return self._login(_body(request))
        if path == "/tokens":
            return self._tokens(_body(request))
        if path.startswith("/sms/"):
            return self._sms(path, _body(request))
        self.refreshes += path == "/refresh"
        self.fetches += path == "/locations"
        return self._with_session(path, request.headers.get("authorization", ""))

    def _token(self, scenario: str) -> str:
        self._issued += 1
        return f"sim.{scenario}.{self._issued}"

    def _login(self, body: dict[str, Any]) -> httpx.Response:
        scenario = body.get("scenario", "")
        if scenario == "down":
            return httpx.Response(503)
        if scenario == "wrong_password":
            return httpx.Response(401)
        if body.get("sms"):
            targets = _CHANNELS if body.get("by_email") else _TARGETS
            return httpx.Response(200, json={"login_id": scenario, "targets": targets})
        return httpx.Response(200, json={"token": self._token(scenario)})

    def _sms(self, path: str, body: dict[str, Any]) -> httpx.Response:
        scenario = body.get("login_id", "")
        if path == "/sms/send":
            known = body.get("target") in {*dict(_TARGETS), *dict(_CHANNELS)}
            self.codes_sent += known
            return httpx.Response(200 if known else 401, json={"login_id": scenario})
        if path == "/sms/address":
            if body.get("address") not in dict(_ADDRESSES):
                return httpx.Response(401)
        elif body.get("code") != _CODE:
            return httpx.Response(401)
        elif body.get("ask_address") and scenario == "multi_address":
            return httpx.Response(200, json={"login_id": scenario, "addresses": _ADDRESSES})
        return httpx.Response(200, json={"token": self._token(scenario)})

    def _tokens(self, body: dict[str, Any]) -> httpx.Response:
        text = body.get("pasted", "")
        self.pasted.append(text)
        found = _PASTED.search(text)
        scenario = found[1] if found else ""
        if scenario == "down":
            return httpx.Response(503)
        if scenario == "wrong_password" or scenario not in _SCENARIOS:
            return httpx.Response(401)
        return httpx.Response(200, json={"token": self._token(scenario)})

    def _with_session(self, path: str, authorization: str) -> httpx.Response:
        parts = authorization.removeprefix("Bearer ").split(".")
        if len(parts) != 3 or parts[0] != "sim" or not parts[2].isdecimal():
            return httpx.Response(401)
        scenario, number = parts[1], int(parts[2])
        if scenario == "expired" or 0 < number <= self._expired_up_to:
            return httpx.Response(401)
        if scenario == "down":
            return httpx.Response(503)
        if path == "/refresh":
            return httpx.Response(200, json={"token": self._token(scenario)})
        if scenario == "malformed":
            return httpx.Response(200, html="<html><body>Maintenance</body></html>")
        return self._data(path, scenario)

    def _data(self, path: str, scenario: str) -> httpx.Response:
        several = scenario in ("multi_address", "partial")
        locations = _LOCATIONS[: 2 if several else 1]
        if path == "/locations":
            token = self._token(scenario)
            return httpx.Response(200, json={"token": token, "locations": locations})
        bills = {"SIM-HOME": _HOME, "SIM-CABIN": _CABIN}
        readable = locations[:1] if scenario == "partial" else locations
        return httpx.Response(
            200,
            json={
                "bills": {item["id"]: bills[item["id"]] for item in readable},
                "complete": scenario != "partial",
            },
        )


def _body(request: httpx.Request) -> dict[str, Any]:
    body = parse_json(httpx.Response(200, content=request.content))
    return body if isinstance(body, dict) else {}


def _format_changed() -> ConnectorError:
    return ConnectorError(ErrorCategory.FORMAT_CHANGED, "missing_fields")


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise TypeError("expected text")
    return value


def _money(minor: int | None) -> Money | None:
    return None if minor is None else believable(Money(minor, "RON"))


def _facts(bill: dict[str, Any], today: date) -> BillFacts:
    return BillFacts(
        provider_bill_id=_text(bill["id"]),
        number=_text(bill["id"]),
        issue_date=today + timedelta(days=bill["due_in_days"] - 20),
        due_date=today + timedelta(days=bill["due_in_days"]),
        total=_money(bill["total"]),
        remaining=_money(bill["remaining"]),
        explicitly_paid=bill["status"] == "paid",
        provider_status=bill["status"],
    )


def _snapshot(locations: Any, answer: Any, today: date) -> Snapshot:
    """Read the two answers. Anything missing is an error, never an empty result."""
    try:
        complete = answer["complete"] is True
        found = []
        for location in locations:
            key = _text(location["id"])
            if key not in answer["bills"] and not complete:
                continue
            found.append(
                LocationFacts(
                    provider_location_id=key,
                    label=_text(location["label"]),
                    bills=tuple(_facts(bill, today) for bill in answer["bills"][key]),
                    balance=_money(location["balance"]),
                )
            )
    except (KeyError, TypeError, ValueError, OverflowError):
        raise _format_changed() from None
    if not found:
        raise _format_changed()
    return Snapshot(locations=tuple(found), complete=complete)


def _new_token(response: httpx.Response) -> str:
    """The token a response hands out; a refusal means the session is over."""
    if response.status_code in (401, 403):
        raise SessionExpired
    try:
        return _text(parse_json(response)["token"])
    except (KeyError, TypeError):
        raise _format_changed() from None


def _authorization(token: object) -> dict[str, str]:
    if not isinstance(token, str):
        raise SessionExpired
    return {"authorization": f"Bearer {token}"}


def _options(pairs: Any) -> tuple[tuple[str, str], ...]:
    try:
        return tuple((_text(key), _text(label)) for key, label in pairs)
    except (TypeError, ValueError):
        raise _format_changed() from None


async def _sign_in_step(ctx: Context, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = await send(ctx.http, "POST", _URL + path, json=body)
    if response.status_code in (401, 403):
        raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "rejected")
    answer = parse_json(response)
    if not isinstance(answer, dict):
        raise _format_changed()
    return answer


def _session(answer: dict[str, Any]) -> Session:
    if not isinstance(answer.get("token"), str):
        raise _format_changed()
    return {"token": answer["token"]}


class SimulatedConnector:
    """Signs in with a user name and password."""

    manifest = Manifest(
        id="simulated", name="Simulated provider", hosts=frozenset({_HOST}), fields=_FIELDS
    )

    def __init__(self) -> None:
        """Start with a provider of its own, so that counts are per instance."""
        self.provider = SimulatedProvider()

    @property
    def transport(self) -> httpx.AsyncBaseTransport:
        """Answer requests in memory."""
        return httpx.MockTransport(self.provider.handle)

    async def _start(
        self, ctx: Context, credentials: Credentials, sms: bool, **more: bool
    ) -> dict[str, Any]:
        scenario = credentials.get("scenario") or "normal"
        if scenario not in _SCENARIOS:
            raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "unknown_scenario")
        body = {
            "username": credentials.get("username"),
            "password": credentials.get("password"),
            "scenario": scenario,
            "sms": sms,
            **more,
        }
        return await _sign_in_step(ctx, "/login", body)

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Sign in at once."""
        return _session(await self._start(ctx, credentials, sms=False))

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Refuse: this connector never asks anything."""
        raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "unexpected_challenge")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Exchange the token for a new one."""
        headers = _authorization(session.get("token"))
        response = await send(ctx.http, "POST", f"{_URL}/refresh", headers=headers)
        renewed = {**session, "token": _new_token(response)}
        ctx.save_session(renewed)
        return renewed

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the locations, which replaces the token, and then their bills."""
        headers = _authorization(session.get("token"))
        response = await send(ctx.http, "GET", f"{_URL}/locations", headers=headers)
        token = _new_token(response)
        ctx.save_session({**session, "token": token})
        try:
            locations = parse_json(response)["locations"]
        except KeyError:
            raise _format_changed() from None
        response = await send(ctx.http, "GET", f"{_URL}/bills", headers=_authorization(token))
        if response.status_code in (401, 403):
            raise SessionExpired
        return _snapshot(locations, parse_json(response), today_in_bucharest(ctx.now()))


class SimulatedSmsConnector(SimulatedConnector):
    """Signs in with a code sent by text message; the accepted code is 123456."""

    manifest = Manifest(
        id="simulated_sms",
        name="Simulated provider (SMS code)",
        hosts=frozenset({_HOST}),
        fields=_FIELDS,
        interactive_login=True,
    )
    _question = "connector.simulated.choose_phone"
    _code_question = "connector.simulated.enter_code"
    _login_options: ClassVar[dict[str, bool]] = {}
    _code_options: ClassVar[dict[str, bool]] = {}

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Ask where to send the code."""
        answer = await self._start(ctx, credentials, sms=True, **self._login_options)
        try:
            options = _options(answer["targets"])
            state = {"login_id": _text(answer["login_id"])}
        except (KeyError, TypeError, ValueError):
            raise _format_changed() from None
        return Challenge("choice", self._question, options, state, sends_code=True)

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Send the code to where was chosen, or check the code."""
        login_id = challenge.state.get("login_id")
        if login_id is None or challenge.kind == "paste":
            raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "unexpected_challenge")
        if challenge.kind == "choice":
            await _sign_in_step(ctx, "/sms/send", {"login_id": login_id, "target": reply})
            state = {"login_id": login_id}
            return Challenge("code", self._code_question, state=state)
        body = {"login_id": login_id, "code": reply, **self._code_options}
        return self._after_code(await _sign_in_step(ctx, "/sms/verify", body))

    def _after_code(self, answer: dict[str, Any]) -> Session | Challenge:
        return _session(answer)


class SimulatedCodesConnector(SimulatedSmsConnector):
    """As Digi does: a code by text message or email, and the password is not kept.

    With the scenario ``multi_address`` it also asks for the address after the code.
    """

    manifest = Manifest(
        id="simulated_codes",
        name="Simulated provider (codes)",
        hosts=frozenset({_HOST}),
        fields=_FIELDS,
        interactive_login=True,
        keeps_credentials=False,
    )
    _question = "connector.simulated.choose_channel"
    _code_question = "connector.simulated.enter_sent_code"
    _login_options: ClassVar[dict[str, bool]] = {"by_email": True}
    _code_options: ClassVar[dict[str, bool]] = {"ask_address": True}

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """As with text messages, and then the address if asked for."""
        if challenge.prompt_key != "connector.simulated.choose_address":
            return await super().answer(ctx, challenge, reply)
        body = {"login_id": challenge.state.get("login_id"), "address": reply}
        return _session(await _sign_in_step(ctx, "/sms/address", body))

    def _after_code(self, answer: dict[str, Any]) -> Session | Challenge:
        if "addresses" not in answer:
            return _session(answer)
        state = {"login_id": answer.get("login_id")}
        options = _options(answer["addresses"])
        return Challenge("choice", "connector.simulated.choose_address", options, state)


class SimulatedPasteConnector(SimulatedConnector):
    """As Vodafone does: the owner pastes tokens copied from the browser.

    A text that contains ``sim-refresh.<scenario>`` is accepted.
    """

    manifest = Manifest(
        id="simulated_paste",
        name="Simulated provider (pasted tokens)",
        hosts=frozenset({_HOST}),
        fields=(),
        interactive_login=True,
        instructions_key="connector.simulated.paste_steps",
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Ask for the text, without a request."""
        return Challenge("paste", "connector.simulated.paste_tokens")

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Exchange what was pasted for a session."""
        if challenge.kind != "paste":
            raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "unexpected_challenge")
        return _session(await _sign_in_step(ctx, "/tokens", {"pasted": reply}))
