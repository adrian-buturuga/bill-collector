"""Engie over several days: what the overview says after each check."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import several_days
import httpx
import pytest
from test_engie import (
    DETAILS,
    NAME,
    PASSWORD,
    USER,
    Provider,
    Row,
    address,
    answer,
    invoice,
    without,
)

from bill_collector import runner as runner_module
from bill_collector.connectors.base import ErrorCategory
from bill_collector.domain.money import Money
from bill_collector.overview import Completeness, Dismissal, dismissal_mark, stop_counting
from bill_collector.runner import AccountPausedError
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.web.present import due_text

OWED = {"RON": 10_000}
NOTHING: dict[str, int] = {}


class World(several_days.World):
    """One Engie account with two addresses that start with nothing."""

    def __init__(self, repo: Repo) -> None:
        self.provider = Provider()
        self.provider.history = {}
        self.provider.owe()
        super().__init__(repo, "engie", self.provider, {"username": USER, "password": PASSWORD})

    def signed_in(self) -> int:
        return sum(request.url.path.endswith("/login") for request in self.requests)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    engine = open_database(tmp_path)
    world = World(Repo(engine))
    monkeypatch.setattr(runner_module, "client_for", world.client)
    yield world
    engine.dispose()


def bill(number: int, **changes: Any) -> Row:
    """A bill of 100 RON."""
    changes = {"invoiced_at": "2026-03-01", "due_date": "2026-05-10", "total": "100.00"} | changes
    return invoice(number, **changes)


def unpaid(number: int, **changes: Any) -> Row:
    return bill(number, unpaid="100.00", **changes)


def owes(world: World, number: int, place: int = 1) -> None:
    """The bill is listed at the address and in the balance details."""
    world.provider.history[place] = [unpaid(number)]
    world.provider.owe((8000 + place, unpaid(number)))


def pays(world: World, number: int, place: int = 1) -> None:
    world.provider.history[place] = [bill(number)]
    world.provider.owe()


def step(world: World, owed: dict[str, int], *, days: float = 1) -> None:
    assert world.check(days=days) is RunOutcome.OK
    world.assert_fine(owed)


@pytest.mark.parametrize("addresses", [1, 2])
def test_a_bill_appears_is_raised_and_is_paid(world: World, addresses: int) -> None:
    world.provider.addresses = [address(number) for number in range(1, addresses + 1)]
    step(world, NOTHING)
    owes(world, 1)
    step(world, OWED)
    raised = bill(1, total="150.00", unpaid="150.00")
    world.provider.history[1] = [raised]
    world.provider.owe((8001, raised))
    step(world, {"RON": 15_000})
    world.provider.history[1] = [bill(1, total="150.00")]
    world.provider.owe()
    for days_later in (1, 3, 30):
        step(world, NOTHING, days=days_later)


@pytest.mark.parametrize("addresses", [1, 2])
def test_an_address_without_bills_gets_pays_and_gets_bills_again(
    world: World, addresses: int
) -> None:
    world.provider.addresses = [address(number) for number in range(1, addresses + 1)]
    for days_later in (1, 1, 3):
        step(world, NOTHING, days=days_later)
    owes(world, 1)
    for days_later in (1, 3, 20):
        step(world, OWED, days=days_later)
    pays(world, 1)
    for days_later in (1, 3, 20):
        step(world, NOTHING, days=days_later)
    world.provider.history[1] = [bill(1), unpaid(2)]
    world.provider.owe((8001, unpaid(2)))
    for days_later in (1, 3, 20):
        step(world, OWED, days=days_later)


def test_one_address_becomes_two(world: World) -> None:
    world.provider.addresses = [address(1)]
    owes(world, 1)
    step(world, OWED)
    world.provider.addresses = [address(1), address(2)]
    # The first address is given no balance any more; the debt stays, the new one owes nothing.
    step(world, OWED)
    assert world.places()["2"].balance is not None
    pays(world, 1)
    for _ in range(3):
        assert world.check() is RunOutcome.OK
        # The kept balance is higher than the bills: a warning, and no debt hidden.
        assert world.overview().total.mismatch
        assert world.overview().completeness is not Completeness.COMPLETE
    view = world.places()["1"]
    assert view.balance_from is not None
    mark = dismissal_mark(view, "balance")
    assert stop_counting(world.repo, view.id, "balance", mark, world.now) is Dismissal.DONE
    world.assert_fine(NOTHING)
    step(world, NOTHING)
    owes(world, 2)
    step(world, OWED)


def test_a_second_address_with_its_own_debt_hides_nothing(world: World) -> None:
    world.provider.addresses = [address(1)]
    owes(world, 1)
    step(world, OWED)
    world.provider.addresses = [address(1), address(2)]
    world.provider.history = {1: [unpaid(1)], 2: [unpaid(2)]}
    world.provider.owe((8001, unpaid(1)), (8002, unpaid(2)))
    assert world.check() is RunOutcome.OK
    assert world.owed() == {"RON": 20_000}


def test_a_moved_bill_changes_address_and_household(world: World) -> None:
    owes(world, 1)
    step(world, OWED)
    parents = world.repo.add_household("Parents").id
    second = next(
        item for item in world.repo.list_locations() if item.provider_location_id == "5501002"
    )
    world.repo.assign_location(second.id, parents)
    world.provider.history = {1: [], 2: [unpaid(1)]}
    world.provider.owe((8002, unpaid(1)))
    step(world, OWED)
    assert world.bills() == [("5501002", "910001")]
    totals = {item.name: item.amounts.upcoming for item in world.overview().households}
    assert totals == {"Home": NOTHING, "Parents": OWED}


def test_a_bill_leaves_the_single_address_that_kept_a_balance(world: World) -> None:
    world.provider.addresses = [address(1)]
    owes(world, 1)
    step(world, OWED)
    world.provider.addresses = [address(1), address(2)]
    world.provider.history = {1: [], 2: [unpaid(1)]}
    world.provider.owe((8002, unpaid(1)))
    step(world, OWED)


def test_an_unpaid_bill_older_than_the_history(world: World) -> None:
    world.provider.addresses = [address(1)]
    old = unpaid(9, invoiced_at="2024-01-10", due_date="2024-02-10")
    world.provider.owe((8001, old))
    for days_later in (1, 3, 30):
        step(world, OWED, days=days_later)
    # Once paid it is on no list at all: that is not proof, so it stays until the owner says.
    world.provider.owe()
    for _ in range(3):
        assert world.check() is RunOutcome.OK
        assert world.owed() == OWED
        [row] = world.open_rows()
        assert row.no_longer_listed
    world.repo.set_manual_paid(row.bill_id, True, world.now)
    world.assert_fine(NOTHING)
    step(world, NOTHING)


def test_an_outage_in_the_middle_of_a_fetch(world: World) -> None:
    owes(world, 1)
    step(world, OWED)
    pays(world, 1)
    world.override = lambda request: (
        httpx.Response(502) if "history-only/5501002" in request.url.path else None
    )
    for _ in range(3):
        assert world.check() is RunOutcome.FAILED
        assert world.category() == ErrorCategory.PROVIDER_UNAVAILABLE
        assert world.owed() == OWED
    assert world.overview().completeness is not Completeness.COMPLETE
    world.override = lambda request: None
    step(world, NOTHING)


def test_an_expired_session(world: World) -> None:
    step(world, NOTHING)
    step(world, NOTHING, days=0.02)  # half an hour later, with the same session
    assert world.signed_in() == 1
    step(world, NOTHING)
    assert world.signed_in() == 2
    refusals = iter([httpx.Response(401)])
    world.override = lambda request: (
        next(refusals, None) if "placesof" in request.url.path else None
    )
    step(world, NOTHING, days=0.02)
    assert world.signed_in() == 3


@pytest.mark.parametrize(
    "response",
    [
        answer([], error=True),
        answer([], message=f"try later {NAME}"),
        answer([], errors=["try later"]),
        httpx.Response(200, json={"error": True, "data": []}),
    ],
    ids=["error", "message", "errors", "bare error"],
)
@pytest.mark.parametrize("path", ["history-only", DETAILS])
def test_an_error_beside_empty_data_pays_nothing(
    world: World, path: str, response: httpx.Response
) -> None:
    owes(world, 1)
    step(world, OWED)
    world.override = lambda request: response if path in request.url.path else None
    for _ in range(3):
        assert world.check() is RunOutcome.FAILED
        assert world.owed() == OWED
    assert world.overview().completeness is not Completeness.COMPLETE


def test_a_debt_of_no_address_pays_nothing(world: World) -> None:
    owes(world, 1)
    step(world, OWED)
    world.provider.history[1] = [bill(1), bill(2)]
    world.provider.owe((9999, unpaid(7)))
    for _ in range(3):
        assert world.check() is RunOutcome.PARTIAL
        # Engie says that both bills are paid; the debt that has no address may still be owed.
        assert world.owed() == NOTHING
        assert world.overview().completeness is Completeness.INCOMPLETE
    assert {item.remaining for item in world.repo.list_bills()} == {Money(0, "RON")}


@pytest.mark.parametrize("addresses", [1, 2])
def test_only_paid_bills_beside_a_debt_of_no_address(world: World, addresses: int) -> None:
    world.provider.addresses = [address(number) for number in range(1, addresses + 1)]
    world.provider.history = {1: [bill(1)]}
    step(world, NOTHING)
    world.provider.history = {1: [bill(1), bill(2)]}
    world.provider.owe((9999, unpaid(7)))
    assert world.check() is RunOutcome.PARTIAL
    overview = world.overview()
    assert overview.completeness is Completeness.INCOMPLETE
    assert due_text(overview.total, overview.completeness) != "data.nothing_to_pay"
    # The bill that is new says 0 like the old one, and nothing about them is unknown.
    assert {item.remaining for item in world.repo.list_bills()} == {Money(0, "RON")}
    assert not overview.total.unknown_bills
    world.provider.owe()
    step(world, NOTHING)


def two_addresses_settled(world: World) -> None:
    """Both addresses have nothing to pay; the first one has a paid bill."""
    world.provider.history = {1: [bill(1)]}
    step(world, NOTHING)


def test_an_overpayment_is_no_missing_debt(world: World) -> None:
    two_addresses_settled(world)
    world.provider.total = "-50.00"
    for days_later in (1, 3, 30):
        step(world, NOTHING, days=days_later)
    assert world.places()["2"].balance == Money(0, "RON")
    # A new bill counts in full; the credit is not taken off it.
    world.provider.history[1] = [bill(1), unpaid(2)]
    world.provider.owe((8001, unpaid(2)))
    world.provider.total = "50.00"
    step(world, OWED)


def test_a_listed_credit_note_is_no_missing_debt(world: World) -> None:
    note = bill(3, total="-50.00", unpaid="-50.00")
    world.provider.history = {1: [unpaid(1), note]}
    world.provider.owe((8001, unpaid(1)), (8001, note))
    for days_later in (1, 3, 30):
        step(world, OWED, days=days_later)
    assert world.places()["2"].balance == Money(0, "RON")


def test_a_credit_does_not_count_among_the_amounts_the_bills_name(world: World) -> None:
    note = bill(3, total="-50.00", unpaid="-50.00")
    world.provider.history = {1: [unpaid(1), note]}
    world.provider.owe((8001, unpaid(1)), (8001, note))
    # Below what the bill names, above what it and the credit make together.
    world.provider.total = "75.00"
    for days_later in (1, 3):
        step(world, OWED, days=days_later)


def test_a_fee_that_no_bill_names_stays_incomplete(world: World) -> None:
    two_addresses_settled(world)
    world.provider.total = "12.00"
    for days_later in (1, 3, 30):
        assert world.check(days=days_later) is RunOutcome.PARTIAL
        assert world.owed() == NOTHING
        assert world.overview().completeness is Completeness.INCOMPLETE
    world.provider.total = None
    step(world, NOTHING)


def test_a_credit_at_the_very_first_check(world: World) -> None:
    world.provider.total = "-50.00"
    for days_later in (1, 1, 30):
        step(world, NOTHING, days=days_later)
    assert {view.balance for view in world.places().values()} == {Money(0, "RON")}


def test_an_amount_that_is_left_out_is_not_paid(world: World) -> None:
    owes(world, 1)
    step(world, OWED)
    world.provider.history[1] = [without(bill(1), "unpaid")]
    world.provider.owe()
    for _ in range(3):
        world.check()
        assert world.owed() == OWED


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": True, "description": "wrong password"}),
        httpx.Response(500, text="wrong password"),
        httpx.Response(500, html="wrong password"),
        httpx.Response(400, json={"error": True, "description": "wrong password"}),
        httpx.Response(422, json={"error": True, "description": "wrong password"}),
    ],
    ids=["500 json", "500 text", "500 labelled text", "400", "422"],
)
def test_a_refused_password_is_sent_once(world: World, response: httpx.Response) -> None:
    world.override = lambda request: response
    assert world.check() is RunOutcome.FAILED
    for _ in range(3):
        with pytest.raises(AccountPausedError):
            world.check()
    assert len(world.requests) == 1
    assert world.repo.list_accounts()[0].state is AccountState.ACTION_REQUIRED
