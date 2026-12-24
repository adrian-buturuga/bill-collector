"""PPC over several days: what the overview says after each check.

The real runner, database and overview, with invented replies and a clock of its own.
"""

import asyncio
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from contract import NOW
from test_ppc import (
    LOGIN,
    NAME,
    PASSWORD,
    USER,
    Provider,
    Row,
    address,
    bill,
    document,
    group,
    reply,
    rows,
)

from bill_collector import runner as runner_module
from bill_collector.attempts import Attempts
from bill_collector.connectors.base import Connector, ErrorCategory
from bill_collector.connectors.http import restricted_client
from bill_collector.connectors.registry import Registry
from bill_collector.overview import (
    BillRow,
    Completeness,
    HouseholdOverview,
    LocationView,
    Overview,
    build_overview,
)
from bill_collector.runner import AccountPausedError, Runner
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.vault import Vault

OWED = {"RON": 10_000}
NOTHING: dict[str, int] = {}


class World:
    """One PPC account with two addresses that start with nothing."""

    def __init__(self, repo: Repo) -> None:
        self.repo = repo
        self.now = NOW
        self.provider = Provider()
        self.provider.bills = {"551": rows([]), "552": rows([])}
        self.provider.list_unpaid()
        self.override: Callable[[httpx.Request], httpx.Response | None] = lambda request: None
        self.requests: list[httpx.Request] = []
        self.home = repo.add_household("Home").id
        self.account = repo.add_account(self.home, "ppc", "PPC").id
        self.vault = Vault(repo, bytes(range(32)), lambda: self.now)
        self.vault.store(self.account, "credentials", {"username": USER, "password": PASSWORD})
        registry = Registry(enable_simulated=False, providers=["ppc"])
        attempts = Attempts(lambda: self.now)
        self.runner = Runner(repo, self.vault, registry, lambda: self.now, attempts)

    def client(self, connector: Connector) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.override(request) or self.provider.handle(request)

        return restricted_client(connector.manifest.hosts, transport=httpx.MockTransport(handle))

    def check(self, *, days: float = 1) -> RunOutcome:
        """Some time later, one check."""
        self.now += timedelta(days=days)
        return asyncio.run(self.runner.check(self.account))

    def overview(self) -> Overview:
        return build_overview(self.repo, self.now)

    def category(self) -> str | None:
        return self.repo.list_runs(self.account, 1)[0].category

    def owed(self) -> dict[str, int]:
        total = self.overview().total
        return {
            currency: total.due_now.get(currency, 0) + total.upcoming.get(currency, 0)
            for currency in {*total.due_now, *total.upcoming}
        }

    def places(self) -> dict[str, LocationView]:
        """By the number each label starts with."""
        households: tuple[HouseholdOverview, ...] = self.overview().households
        return {
            view.label.split()[0]: view
            for household in households
            for account in household.accounts
            for view in account.locations
        }

    def bills(self) -> list[tuple[str, str]]:
        """The stored bills, by address and ID."""
        places = {item.id: item.provider_location_id for item in self.repo.list_locations()}
        return sorted(
            (places[item.location_id], item.provider_bill_id) for item in self.repo.list_bills()
        )

    def open_rows(self) -> list[BillRow]:
        return [row for household in self.overview().households for row in household.bills]

    def assert_fine(self, owed: dict[str, int]) -> None:
        """This much to pay, and nothing that calls for attention."""
        overview = self.overview()
        assert self.owed() == owed
        assert overview.completeness is Completeness.COMPLETE
        assert not overview.total.mismatch


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    engine = open_database(tmp_path)
    world = World(Repo(engine))
    monkeypatch.setattr(runner_module, "client_for", world.client)
    yield world
    engine.dispose()


def old(number: int, **changes: Any) -> Row:
    """A bill of 100 RON, issued long enough ago to be on the unpaid list if it is open."""
    changes = {"date": "2026-03-01T00:00", "maturity": "2026-05-10T00:00"} | changes
    return bill(number, amount="100.00", **changes)


def unpaid(number: int, **changes: Any) -> Row:
    return document(number, balance="100.00", maturity="2026-05-10T00:00", **changes)


def one_address(world: World) -> None:
    world.provider.addresses = rows([group([address(1)])])


def owing(world: World) -> None:
    one_address(world)
    world.provider.bills["551"] = rows([old(1)])
    world.provider.list_unpaid(unpaid(1))
    assert world.check() is RunOutcome.OK
    world.assert_fine(OWED)


@pytest.mark.parametrize(
    "listed",
    [
        {"Rows": "", "errorCode": "17", "message": f"try later {NAME}"},
        {"Rows": {"Row": {"documentList": "", "message": "unavailable"}}},
    ],
    ids=["beside Rows", "beside the list"],
)
def test_an_error_beside_an_empty_list_pays_nothing(world: World, listed: Row) -> None:
    owing(world)
    world.provider.unpaid = listed
    for _ in range(3):
        assert world.check() is RunOutcome.FAILED
        assert world.category() == ErrorCategory.FORMAT_CHANGED
        assert world.owed() == OWED
    assert world.overview().completeness is not Completeness.COMPLETE


def test_a_bill_that_leaves_the_invoice_list_counts_once(world: World) -> None:
    world.provider.bills = {"551": rows([old(5)]), "552": rows([old(1)])}
    world.provider.list_unpaid(unpaid(1))
    world.check()
    world.assert_fine(OWED)
    [before] = world.open_rows()
    world.provider.bills["552"] = rows([old(6)])
    for _ in range(3):
        world.check()
        world.assert_fine(OWED)
        [row] = world.open_rows()
        assert (row.bill_id, row.location_label.split()[0]) == (before.bill_id, "1")
    assert world.bills() == [("551", "7001"), ("551", "7005"), ("552", "7006")]
    # Paid and on no list any more: absence does not say so, the owner has to.
    world.provider.list_unpaid()
    world.check()
    [row] = world.open_rows()
    assert row.no_longer_listed
    world.repo.set_manual_paid(row.bill_id, True, world.now)
    world.assert_fine(NOTHING)


def test_a_document_that_becomes_a_bill_elsewhere_counts_once(world: World) -> None:
    world.provider.list_unpaid(unpaid(1))
    world.check()
    world.assert_fine(OWED)
    assert world.bills() == [("551", "7001")]
    world.provider.bills["552"] = rows([old(1)])
    world.check()
    world.assert_fine(OWED)
    assert world.bills() == [("552", "7001")]
    world.provider.list_unpaid()
    for days in (1, 5, 30):
        world.check(days=days)
        world.assert_fine(NOTHING)


def test_the_order_of_the_addresses_does_not_matter(world: World) -> None:
    world.provider.bills = {"551": rows([old(1)]), "552": rows([old(1)])}
    world.provider.list_unpaid(unpaid(1), unpaid(2))
    world.check()
    stored = [("551", "7001"), ("551", "7002")]
    assert world.bills() == stored
    for order in ([2, 1], [1, 2], [2, 1]):
        world.provider.addresses = rows([group([address(number) for number in order])])
        world.check()
        # The bill that both list goes to the first one, the unbilled document stays.
        first = f"55{order[0]}"
        assert world.bills() == sorted([(first, "7001"), ("551", "7002")])
        world.assert_fine({"RON": 20_000})


def test_a_bill_listed_at_both_addresses_counts_once(world: World) -> None:
    world.provider.bills = {"551": rows([old(1)]), "552": rows([old(1)])}
    world.provider.list_unpaid(unpaid(1))
    for _ in range(3):
        world.check(days=3)
        world.assert_fine(OWED)
    assert world.places()["2"].balance is not None


def test_an_address_that_starts_without_bills(world: World) -> None:
    one_address(world)

    def stays(owed: dict[str, int], *days: int) -> None:
        for step in days:
            assert world.check(days=step) is RunOutcome.OK
            world.assert_fine(owed)

    stays(NOTHING, 1, 1, 3)
    world.provider.bills["551"] = rows([old(1)])
    world.provider.list_unpaid(unpaid(1))
    stays(OWED, 1, 1, 3, 20)
    world.provider.list_unpaid()
    stays(NOTHING, 1, 3, 20)
    later = old(2, date="2026-04-01T00:00", maturity="2026-05-20T00:00")
    world.provider.bills["551"] = rows([old(1), later])
    world.provider.list_unpaid(unpaid(2))
    stays(OWED, 1, 1, 3, 20)


def test_a_list_with_only_a_foreign_document_pays_nothing(world: World) -> None:
    owing(world)
    world.provider.list_unpaid(document(77, paymentCode="555"))
    for _ in range(3):
        assert world.check() is RunOutcome.PARTIAL
        assert world.owed() == OWED
        [row] = world.open_rows()
        assert row.remaining_from is not None
    assert world.repo.list_accounts()[0].state is AccountState.FAILING
    assert world.overview().completeness is not Completeness.COMPLETE


def test_a_moved_bill_changes_household_with_its_address(world: World) -> None:
    world.provider.bills["551"] = rows([old(1)])
    world.provider.list_unpaid(unpaid(1))
    world.check()
    parents = world.repo.add_household("Parents").id
    second = next(
        item for item in world.repo.list_locations() if item.provider_location_id == "552"
    )
    world.repo.assign_location(second.id, parents)
    world.provider.bills = {"551": rows([]), "552": rows([old(1)])}
    world.check()
    totals = {item.name: item.amounts.upcoming for item in world.overview().households}
    assert totals == {"Home": NOTHING, "Parents": OWED}


@pytest.mark.parametrize(
    "answer",
    [
        reply({"message": "wrong password"}, 500),
        httpx.Response(500, text="wrong password"),
        httpx.Response(500, json={"message": "wrong password"}),
        httpx.Response(500, html="wrong password"),
    ],
    ids=["soap", "text", "json", "labelled text"],
)
def test_a_password_answered_with_500_and_a_message_is_sent_once(
    world: World, answer: httpx.Response
) -> None:
    world.override = lambda request: answer
    assert world.check() is RunOutcome.FAILED
    for _ in range(3):
        with pytest.raises(AccountPausedError):
            world.check()
    assert len(world.requests) == 1
    assert world.repo.list_accounts()[0].state is AccountState.ACTION_REQUIRED


def sids(world: World) -> set[str]:
    return {request.headers["sid"] for request in world.requests}


def test_the_session_keeps_the_sid_of_its_sign_in(world: World) -> None:
    world.check()
    world.check(days=0.02)  # half an hour later, with the same session
    assert [r.headers["soapaction"].strip('"') for r in world.requests].count(LOGIN) == 1
    assert len(sids(world)) == 1


@pytest.mark.parametrize("lasts", ["60", "0", "119"])
def test_a_token_said_to_last_seconds_is_still_used(world: World, lasts: str) -> None:
    world.provider.token["expires_in"] = lasts
    assert world.check() is RunOutcome.OK
    assert world.repo.list_accounts()[0].state is AccountState.OK


def test_an_implausible_issue_date_pays_nothing(world: World) -> None:
    owing(world)
    world.provider.bills["551"] = rows([old(1, date="0001-01-01T00:00")])
    world.provider.list_unpaid()
    world.check()
    assert world.owed() == OWED


def test_bills_that_are_paid_quickly_after_an_empty_start(world: World) -> None:
    one_address(world)

    def step(days: int, owed: dict[str, int]) -> None:
        assert world.check(days=days) is RunOutcome.OK
        world.assert_fine(owed)
        assert world.places()["1"].old_since is None

    step(1, NOTHING)
    first = old(1, date="2026-03-16T00:00")  # the day before it is listed
    world.provider.bills["551"] = rows([first])
    world.provider.list_unpaid(unpaid(1))
    step(1, OWED)
    # Paid, but so new that the list may not be trusted yet: the amount stays for some days.
    world.provider.list_unpaid()
    step(1, OWED)
    step(1, OWED)
    for days in (1, 1, 20):
        step(days, NOTHING)
    world.provider.bills["551"] = rows([first, old(2, date="2026-05-01T00:00")])
    world.provider.list_unpaid(unpaid(2))
    step(40, OWED)
    step(3, OWED)
