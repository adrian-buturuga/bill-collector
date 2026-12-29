import ast
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from contract import NOW, ConnectorContract, Harness

from bill_collector.connectors import registry as registry_module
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
from bill_collector.connectors import simulated
from bill_collector.connectors.registry import Registry
from bill_collector.connectors.simulated import (
    SimulatedCodesConnector,
    SimulatedConnector,
    SimulatedPasteConnector,
    SimulatedSmsConnector,
)
from bill_collector.domain.bills import BillStatus, derive_status, today_in_bucharest


def credentials(scenario: str = "normal") -> Credentials:
    return {"username": "demo", "password": "not-a-real-password", "scenario": scenario}


class SimulatedContract(ConnectorContract):
    def credentials(self) -> Credentials:
        return credentials()

    def wrong_credentials(self) -> Credentials:
        return credentials("wrong_password")

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        assert isinstance(connector, SimulatedConnector)
        return connector.provider.handle(request)

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        assert isinstance(connector, SimulatedConnector)
        connector.provider.expire_sessions()
        return connector.provider.handle(request)

    def issued_token(self, response: httpx.Response) -> str | None:
        token = response.json().get("token")
        assert token is None or isinstance(token, str)
        return token


class TestSimulated(SimulatedContract):
    def connector(self) -> Connector:
        return SimulatedConnector()


class TestSimulatedSms(SimulatedContract):
    def connector(self) -> Connector:
        return SimulatedSmsConnector()

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        choice = await connector.login(ctx, credentials)
        assert isinstance(choice, Challenge) and choice.kind == "choice"
        code = await connector.answer(ctx, choice, choice.options[0][0])
        assert isinstance(code, Challenge) and code.kind == "code"
        session = await connector.answer(ctx, code, "123456")
        assert not isinstance(session, Challenge)
        return session


class TestSimulatedCodes(SimulatedContract):
    def connector(self) -> Connector:
        return SimulatedCodesConnector()

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        choice = await connector.login(ctx, credentials)
        assert isinstance(choice, Challenge) and choice.kind == "choice"
        code = await connector.answer(ctx, choice, choice.options[1][0])
        assert isinstance(code, Challenge) and code.kind == "code"
        session = await connector.answer(ctx, code, "123456")
        assert not isinstance(session, Challenge)
        return session


class TestSimulatedPaste(SimulatedContract):
    def connector(self) -> Connector:
        return SimulatedPasteConnector()

    def credentials(self) -> Credentials:
        return {"pasted": "sim-refresh.normal"}

    def wrong_credentials(self) -> Credentials:
        return {"pasted": "sim-refresh.wrong_password"}

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        question = await connector.login(ctx, {})
        assert isinstance(question, Challenge) and question.kind == "paste"
        session = await connector.answer(ctx, question, credentials["pasted"])
        assert not isinstance(session, Challenge)
        return session


def test_the_codes_provider_asks_where_to_send_and_keeps_no_password() -> None:
    connector = SimulatedCodesConnector()
    harness = harness_for(connector)
    choice = harness.run(lambda ctx: connector.login(ctx, credentials()))
    assert isinstance(choice, Challenge)
    assert [key for key, _ in choice.options] == ["sms", "email"]
    assert not connector.manifest.keeps_credentials and connector.manifest.interactive_login
    assert connector.provider.codes_sent == 0
    code = harness.run(lambda ctx: connector.answer(ctx, choice, "email"))
    assert isinstance(code, Challenge) and connector.provider.codes_sent == 1
    for challenge in (choice, code):
        assert credentials()["password"] not in str(challenge.state)


def test_the_codes_provider_asks_for_the_address_if_there_are_several() -> None:
    connector = SimulatedCodesConnector()
    harness = harness_for(connector)

    async def steps(ctx: Context) -> Session | Challenge:
        choice = await connector.login(ctx, credentials("multi_address"))
        assert isinstance(choice, Challenge)
        code = await connector.answer(ctx, choice, "sms")
        assert isinstance(code, Challenge)
        address = await connector.answer(ctx, code, "123456")
        assert isinstance(address, Challenge) and address.kind == "choice"
        assert address.prompt_key != choice.prompt_key and len(address.options) == 2
        return await connector.answer(ctx, address, address.options[1][0])

    session = harness.run(steps)
    assert not isinstance(session, Challenge) and "token" in session
    assert connector.provider.codes_sent == 1


def test_the_paste_provider_asks_at_once_without_a_request() -> None:
    connector = SimulatedPasteConnector()
    harness = harness_for(connector)
    question = harness.run(lambda ctx: connector.login(ctx, {}))
    assert isinstance(question, Challenge) and question.kind == "paste"
    assert harness.requests == []
    assert connector.manifest.fields == () and connector.manifest.instructions_key


def test_the_contract_notices_a_choice_that_does_not_say_it_sends_a_code() -> None:
    class Silent(SimulatedSmsConnector):
        async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
            choice = await super().login(ctx, credentials)
            assert isinstance(choice, Challenge)
            return replace(choice, sends_code=False)

    class Broken(TestSimulatedSms):
        def connector(self) -> Connector:
            return Silent()

    with pytest.raises(AssertionError, match="sends_code is missing"):
        Broken().test_a_choice_that_sends_a_code_says_so()


def harness_for(connector: SimulatedConnector) -> Harness:
    return Harness(connector, connector.provider.handle)


def signed_in(scenario: str) -> tuple[Harness, Session]:
    harness = harness_for(SimulatedConnector())
    result = harness.run(lambda ctx: harness.connector.login(ctx, credentials(scenario)))
    assert not isinstance(result, Challenge)
    return harness, result


def fetched(scenario: str) -> Snapshot:
    harness, session = signed_in(scenario)
    return harness.run(lambda ctx: harness.connector.fetch(ctx, session))


def test_normal_has_each_kind_of_bill() -> None:
    snapshot = fetched("normal")
    today = today_in_bucharest(NOW)
    (location,) = snapshot.locations
    statuses = [derive_status(bill, today) for bill in location.bills]
    assert sorted(statuses) == sorted(
        [BillStatus.PAID, BillStatus.UNPAID, BillStatus.OVERDUE, BillStatus.UNKNOWN]
    )
    assert snapshot.complete


def test_due_dates_follow_the_clock() -> None:
    harness, session = signed_in("normal")

    async def later(ctx: Context) -> Snapshot:
        ctx.now = lambda: NOW + timedelta(days=100)
        return await harness.connector.fetch(ctx, session)

    before = harness.run(lambda ctx: harness.connector.fetch(ctx, session))
    after = harness.run(later)
    for old, new in zip(before.locations[0].bills, after.locations[0].bills, strict=True):
        assert old.due_date and new.due_date
        assert new.due_date - old.due_date == timedelta(days=100)
        assert new.provider_bill_id == old.provider_bill_id


def test_multi_address() -> None:
    snapshot = fetched("multi_address")
    assert len({location.provider_location_id for location in snapshot.locations}) == 2
    assert snapshot.complete


def test_partial_is_not_presented_as_complete() -> None:
    snapshot = fetched("partial")
    assert snapshot.locations and not snapshot.complete


@pytest.mark.parametrize(
    "scenario, category",
    [
        ("wrong_password", ErrorCategory.INVALID_CREDENTIALS),
        ("down", ErrorCategory.PROVIDER_UNAVAILABLE),
        ("no such thing", ErrorCategory.INVALID_CREDENTIALS),
        ("sms", ErrorCategory.INVALID_CREDENTIALS),
    ],
)
def test_scenarios_failing_at_login(scenario: str, category: ErrorCategory) -> None:
    with pytest.raises(ConnectorError) as caught:
        signed_in(scenario)
    assert caught.value.category is category


def test_malformed() -> None:
    with pytest.raises(ConnectorError) as caught:
        fetched("malformed")
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"token": "sim.normal.99", "locations": []},
        {"token": "sim.normal.99", "locations": "private"},
        {"token": "sim.normal.99", "locations": [{"id": 1, "label": "x", "balance": None}]},
        {
            "token": "sim.normal.99",
            "locations": [{"id": "unlisted", "label": "x", "balance": None}],
        },
        ["private"],
    ],
)
def test_missing_or_wrong_fields_are_never_no_bills(payload: object) -> None:
    harness, session = signed_in("normal")
    real = harness.handler
    harness.handler = lambda request: (
        httpx.Response(200, json=payload) if request.url.path == "/locations" else real(request)
    )
    with pytest.raises(ConnectorError) as caught:
        harness.run(lambda ctx: harness.connector.fetch(ctx, session))
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED


def test_expired_scenario_cannot_be_refreshed() -> None:
    harness, session = signed_in("expired")
    with pytest.raises(SessionExpired):
        harness.run(lambda ctx: harness.connector.fetch(ctx, session))
    with pytest.raises(SessionExpired):
        harness.run(lambda ctx: harness.connector.refresh(ctx, session))


def test_refresh_replaces_and_saves_the_token() -> None:
    harness, session = signed_in("normal")
    new = harness.run(lambda ctx: harness.connector.refresh(ctx, session))
    assert new != session
    assert harness.saved[-1][1] == new


@pytest.mark.parametrize("session", [{}, {"token": 5}, {"token": "garbage"}])
def test_session_without_a_usable_token_is_expired(session: Session) -> None:
    harness = harness_for(SimulatedConnector())
    with pytest.raises(SessionExpired):
        harness.run(lambda ctx: harness.connector.fetch(ctx, session))


def test_provider_counts_calls() -> None:
    connector = SimulatedConnector()
    harness = harness_for(connector)
    session = harness.run(lambda ctx: connector.login(ctx, credentials()))
    assert not isinstance(session, Challenge)
    harness.run(lambda ctx: connector.refresh(ctx, session))
    harness.run(lambda ctx: connector.fetch(ctx, session))
    harness.run(lambda ctx: connector.fetch(ctx, session))
    provider = connector.provider
    assert (provider.logins, provider.refreshes, provider.fetches) == (1, 1, 2)


def challenge_at(kind: str) -> tuple[Harness, Challenge]:
    harness = harness_for(SimulatedSmsConnector())
    result = harness.run(lambda ctx: harness.connector.login(ctx, credentials()))
    assert isinstance(result, Challenge)
    if kind == "code":
        choice = result
        result = harness.run(lambda ctx: harness.connector.answer(ctx, choice, "sms_2"))
        assert isinstance(result, Challenge)
    return harness, result


@pytest.mark.parametrize("kind, reply", [("choice", "sms_9"), ("code", "000000")])
def test_wrong_reply_can_be_tried_again(kind: str, reply: str) -> None:
    harness, challenge = challenge_at(kind)
    with pytest.raises(ConnectorError) as caught:
        harness.run(lambda ctx: harness.connector.answer(ctx, challenge, reply))
    assert caught.value.category is ErrorCategory.INVALID_CREDENTIALS
    right = "sms_1" if kind == "choice" else "123456"
    assert harness.run(lambda ctx: harness.connector.answer(ctx, challenge, right))


def test_unexpected_challenge() -> None:
    harness = harness_for(SimulatedConnector())
    _, challenge = challenge_at("code")
    with pytest.raises(ConnectorError):
        harness.run(lambda ctx: harness.connector.answer(ctx, challenge, "123456"))
    sms, challenge = challenge_at("code")
    odd = replace(challenge, state={})
    with pytest.raises(ConnectorError):
        sms.run(lambda ctx: sms.connector.answer(ctx, odd, "123456"))


def test_challenge_state_is_not_in_its_repr() -> None:
    _, challenge = challenge_at("code")
    assert "state" not in repr(challenge)


def test_registry() -> None:
    registry = Registry(enable_simulated=True, providers=())
    assert [c.manifest.id for c in registry.all()] == [
        "simulated",
        "simulated_sms",
        "simulated_codes",
        "simulated_paste",
    ]
    assert registry.get("simulated").manifest.hosts == frozenset({"simulated.invalid"})
    assert not registry.get("simulated").manifest.interactive_login
    assert registry.get("simulated_sms").manifest.interactive_login
    with pytest.raises(KeyError):
        registry.get("nope")


def test_registry_without_simulated() -> None:
    registry = Registry(enable_simulated=False, providers=())
    assert registry.all() == ()
    with pytest.raises(KeyError):
        registry.get("simulated")


def test_connectors_never_import_storage() -> None:
    folder = Path(registry_module.__file__).parent
    for path in folder.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import | ast.ImportFrom):
                assert "storage" not in ast.unparse(node), path.name
    # Also not through something else they import.
    code = (
        "import sys, bill_collector.connectors.registry\n"
        "sys.exit(any(n.startswith('bill_collector.storage') for n in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0  # noqa: S603


def test_an_amount_beyond_any_bill_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(simulated._HOME[0], "total", 10**30)
    with pytest.raises(ConnectorError) as caught:
        fetched("normal")
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
