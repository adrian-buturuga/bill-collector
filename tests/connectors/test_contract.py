"""The contract suite must fail connectors that break the contract."""

from dataclasses import replace

import pytest
from contract import (
    ConnectorContract,
    Handler,
    empty_object,
    rate_limited,
    server_error,
    unexpected_page,
)
from test_simulated import SimulatedContract

from bill_collector.connectors.base import (
    Connector,
    ConnectorError,
    Context,
    ErrorCategory,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.http import parse_json, send
from bill_collector.connectors.simulated import SimulatedConnector
from bill_collector.domain.bills import BillFacts, LocationFacts

URL = "https://simulated.invalid"
FAILED = (AssertionError, pytest.fail.Exception)


class EmptyRefresh(SimulatedConnector):
    async def refresh(self, ctx: Context, session: Session) -> Session:
        return {}


class UnchangedRefresh(SimulatedConnector):
    async def refresh(self, ctx: Context, session: Session) -> Session:
        return session


class UnsavedRefresh(SimulatedConnector):
    async def refresh(self, ctx: Context, session: Session) -> Session:
        ctx.save_session = lambda session: None
        return await super().refresh(ctx, session)


def _bill(data: dict[str, str]) -> BillFacts:
    return BillFacts(data["id"], None, None, None, None, None)


class SwallowsBills(SimulatedConnector):
    """Turns whatever is missing into "no bills" and calls that complete."""

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        headers = {"authorization": f"Bearer {session['token']}"}
        response = await send(ctx.http, "GET", f"{URL}/locations", headers=headers)
        if response.status_code == 401:
            raise SessionExpired
        body = parse_json(response)
        token = body.get("token", session["token"])
        ctx.save_session({**session, "token": token})
        try:
            headers = {"authorization": f"Bearer {token}"}
            answer = await send(ctx.http, "GET", f"{URL}/bills", headers=headers)
            bills = parse_json(answer).get("bills", {})
        except ConnectorError:
            bills = {}
        locations = tuple(
            LocationFacts(item["id"], item["label"], tuple(map(_bill, bills.get(item["id"], []))))
            for item in body.get("locations", [])
        )
        return Snapshot(locations, complete=True)


class ReportsHalf(SimulatedConnector):
    """Goes on when the bills cannot be read, and admits only that something is missing."""

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        headers = {"authorization": f"Bearer {session['token']}"}
        response = await send(ctx.http, "GET", f"{URL}/locations", headers=headers)
        if response.status_code == 401:
            raise SessionExpired
        body = parse_json(response)
        if "token" not in body:
            raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "missing_fields")
        try:
            return await super().fetch(ctx, {**session, "token": body["token"]})
        except (ConnectorError, SessionExpired):
            return Snapshot(self.found(body["locations"]), complete=False)

    def found(self, items: list[dict[str, str]]) -> tuple[LocationFacts, ...]:
        return tuple(LocationFacts(item["id"], item["label"], ()) for item in items)


class LeavesOut(ReportsHalf):
    """The same, without the locations it could not read."""

    def found(self, items: list[dict[str, str]]) -> tuple[LocationFacts, ...]:
        return ()


class NamesNoService(SimulatedConnector):
    manifest = replace(SimulatedConnector.manifest, unique_locations=True)


class NamesAnotherService(NamesNoService):
    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        return replace(await super().fetch(ctx, session), service="1")


def suite(connector: type[SimulatedConnector]) -> ConnectorContract:
    class Suite(SimulatedContract):
        def connector(self) -> Connector:
            return connector()

    return Suite()


def test_refresh_that_loses_the_session_fails() -> None:
    with pytest.raises(SessionExpired):
        suite(EmptyRefresh).test_refresh_then_fetch()


@pytest.mark.parametrize("connector", [EmptyRefresh, UnchangedRefresh, UnsavedRefresh])
def test_refresh_that_does_not_save_the_new_token_fails(
    connector: type[SimulatedConnector],
) -> None:
    with pytest.raises(FAILED):
        suite(connector).test_refreshed_tokens_are_saved_before_the_next_request()


@pytest.mark.parametrize(
    "handler, category",
    [
        (rate_limited, ErrorCategory.RATE_LIMITED),
        (server_error, ErrorCategory.PROVIDER_UNAVAILABLE),
        (unexpected_page, ErrorCategory.FORMAT_CHANGED),
        (empty_object, ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_swallowed_failures_fail(handler: Handler, category: ErrorCategory) -> None:
    with pytest.raises(FAILED):
        suite(SwallowsBills).test_failure_at_any_fetch_request(handler, category)


@pytest.mark.parametrize(
    "handler, category",
    [
        (rate_limited, ErrorCategory.RATE_LIMITED),
        (server_error, ErrorCategory.PROVIDER_UNAVAILABLE),
        (unexpected_page, ErrorCategory.FORMAT_CHANGED),
        (empty_object, ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_a_location_read_in_part_fails_even_if_admitted(
    handler: Handler, category: ErrorCategory
) -> None:
    with pytest.raises(FAILED, match="read in part"):
        suite(ReportsHalf).test_failure_at_any_fetch_request(handler, category)
    suite(LeavesOut).test_failure_at_any_fetch_request(handler, category)


def test_swallowed_expiry_fails() -> None:
    with pytest.raises(FAILED):
        suite(SwallowsBills).test_expiry_at_any_fetch_request()


def test_a_swallowed_bot_page_fails() -> None:
    with pytest.raises(FAILED):
        suite(SwallowsBills).test_bot_page_while_fetching()


@pytest.mark.parametrize("connector", [NamesNoService, NamesAnotherService])
def test_a_location_outside_the_named_service_fails(
    connector: type[SimulatedConnector],
) -> None:
    with pytest.raises(FAILED):
        suite(connector).test_login_then_fetch()
