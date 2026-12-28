"""Vodafone over several days: what the overview says while a balance may lag behind."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
import several_days
from test_vodafone import ACCOUNT, OTHER, PASTED, Row, Site, bill, money

from bill_collector import runner as runner_module
from bill_collector.domain.bills import BillFacts, BillStatus, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.overview import Completeness
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.web.present import due_text


class World(several_days.World):
    """One signed-in Vodafone account."""

    def __init__(self, repo: Repo) -> None:
        self.site = Site()
        super().__init__(repo, "vodafone", self.site, {})
        session = {
            "access": "invented",
            "refresh": PASTED["refreshToken"],
            "account": ACCOUNT,
        }
        self.vault.store(self.account, "session", session)

    def issued(self, number: str, total: float, *, ago: int) -> Row:
        """A bill issued this many days before the next check."""
        day = self.now.date() + timedelta(days=1 - ago)
        return bill(number, day.isoformat(), total, paymentDueDate="2026-05-10")

    def shows(self, bills: list[Row], balance: float, *, days: float = 1) -> None:
        self.site.bills, self.site.balance = bills, balance
        assert self.check(days=days) is RunOutcome.OK

    def another_account_owes(self) -> None:
        account = self.repo.add_account(self.home, "simulated", "Other").id
        amount = Money(2500, "RON")
        facts = BillFacts("x", None, None, None, amount, amount)
        self.repo.save_locations(account, [LocationFacts("x", "x", (facts,))], self.now)
        run_id = self.repo.start_run(account, self.now)
        self.repo.finish_run(run_id, RunOutcome.OK, None, 1, self.now)
        self.repo.set_state(account, AccountState.OK)

    def assert_not_complete(self) -> None:
        overview = self.overview()
        (household,) = overview.households
        assert overview.completeness is not Completeness.COMPLETE
        assert household.completeness is not Completeness.COMPLETE
        assert due_text(overview.total, overview.completeness) == "data.unknown"

    def status(self, total: int) -> BillStatus:
        """Of the open bill with this total, in RON."""
        [row] = [r for r in self.open_rows() if r.total == Money(total * 100, "RON")]
        return row.status


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    engine = open_database(tmp_path)
    world = World(Repo(engine))
    monkeypatch.setattr(runner_module, "client_for", world.client)
    yield world
    engine.dispose()


def unsaid(world: World, number: str, *, ago: int) -> Row:
    """A bill that is listed before Vodafone says its amount."""
    nothing = {"amountDue": None, "leftToPay": None, "paymentStatus": None}
    return world.issued(number, 0, ago=ago) | nothing


def assert_unknown(world: World, completeness: Completeness) -> None:
    """The overview notes unknown amounts. A balance that stands in for them is complete."""
    overview = world.overview()
    (household,) = overview.households
    assert overview.unknown_bills
    assert overview.completeness is household.completeness is completeness
    assert due_text(overview.total, overview.completeness) == "data.unknown"


def filled(row: Row, total: float, balance: float) -> Row:
    return row | {"amountDue": money(total), "leftToPay": money(min(total, balance))}


@pytest.mark.parametrize("before", [True, False], ids=["checked before", "first check"])
def test_a_balance_with_a_new_bill_in_it_is_owed_at_once(world: World, before: bool) -> None:
    old = world.issued("1", 40, ago=40)
    if before:
        world.shows([old], 40)
        world.assert_fine({"RON": 4000})
    new = unsaid(world, "2", ago=0)
    for days in (1, 4):
        world.shows([old, new], 65, days=days)
        assert_unknown(world, Completeness.COMPLETE)
        assert world.owed() == {"RON": 6500}


@pytest.mark.parametrize("before", [True, False], ids=["checked before", "first check"])
def test_a_balance_that_may_be_older_than_the_new_bill(world: World, before: bool) -> None:
    old = world.issued("1", 40, ago=40)
    if before:
        world.shows([old], 40)
    new = unsaid(world, "2", ago=0)
    world.shows([old, new], 40)
    assert_unknown(world, Completeness.INCOMPLETE)
    # Only what was said before is counted.
    assert world.owed() == ({"RON": 4000} if before else {})
    world.shows([old, new], 40, days=4)
    assert_unknown(world, Completeness.COMPLETE)
    assert world.owed() == {"RON": 4000}


def test_the_amount_filled_in_later_leaves_nothing_unknown(world: World) -> None:
    old = world.issued("1", 40, ago=40)
    world.shows([old], 40)
    new = unsaid(world, "2", ago=0)
    world.shows([old, new], 65)
    world.shows([old, filled(new, 25, 65)], 65, days=4)
    world.assert_fine({"RON": 6500})
    assert world.overview().unknown_bills == 0
    assert all(item.total_changed_at is None for item in world.repo.list_bills())


def test_an_older_bill_that_was_paid_is_shown_with_a_warning(world: World) -> None:
    old = world.issued("1", 40, ago=40)
    world.shows([old], 40)
    new = unsaid(world, "2", ago=0)
    for days in (1, 4):
        world.shows([old, new], 25, days=days)
        assert_unknown(world, Completeness.INCOMPLETE)
        # What was last said of the old bill is more than the balance, and stays.
        assert world.owed() == {"RON": 4000}
    world.shows([old, filled(new, 25, 25)], 25)
    world.assert_fine({"RON": 2500})


@pytest.mark.parametrize("balance", [25, 0])
@pytest.mark.parametrize("days", [1, 4], ids=["while new", "no longer new"])
def test_a_mark_on_a_bill_without_an_amount(world: World, balance: float, days: int) -> None:
    new = unsaid(world, "1", ago=0)
    world.shows([new], 25)
    (stored,) = world.repo.list_bills()
    world.repo.set_manual_paid(stored.id, True, world.now)
    world.shows([filled(new, 25, balance)], balance, days=days)
    (stored,) = world.repo.list_bills()
    assert stored.total == Money(2500, "RON") and stored.total_changed_at is None
    # The mark holds only while what is left of the bill stays unsaid.
    assert (stored.manual_paid_at is not None) is (stored.remaining is None)
    # None to a figure is no changed total; a figure for what is left ends the mark.
    assert (stored.manual_paid_at is not None) is (balance == 0 and days == 1)


def test_a_balance_that_may_lag_leaves_no_total_complete(world: World) -> None:
    old = world.issued("1", 50, ago=40)
    world.another_account_owes()
    world.shows([old, world.issued("2", 60, ago=1)], 50)
    world.assert_not_complete()
    assert world.overview().unknown_bills == 2


@pytest.mark.parametrize("before", [0, 50])
def test_a_balance_of_an_earlier_check_does_not_hide_the_new_bill(
    world: World, before: int
) -> None:
    old = world.issued("1", 50, ago=40)
    world.another_account_owes()
    world.shows([old], before)
    assert world.overview().completeness is Completeness.COMPLETE
    new = world.issued("2", 60, ago=1)
    world.shows([old, new], before)
    world.assert_not_complete()
    assert world.status(60) is BillStatus.UNKNOWN
    # What the old bill was known to owe is still counted, beside the other account's 25.
    assert world.owed() == {"RON": 2500 + before * 100}


def test_a_balance_that_grows_above_the_new_bill_is_not_dropped(world: World) -> None:
    old, new = world.issued("1", 50, ago=40), world.issued("2", 60, ago=0)
    world.shows([old, new], 110)
    world.assert_fine({"RON": 11_000})
    for _ in range(3):
        world.shows([old, new], 200)
        world.assert_not_complete()


def test_a_balance_above_a_single_new_bill_is_not_dropped(world: World) -> None:
    old, new = world.issued("1", 50, ago=40), world.issued("2", 60, ago=0)
    world.shows([old, new], 60)
    world.assert_fine({"RON": 6000})
    world.shows([old, new], 200)
    world.assert_not_complete()


def test_a_bill_paid_within_days_of_its_issue(world: World) -> None:
    new = world.issued("1", 60, ago=1)
    world.shows([new], 60)
    assert world.owed() == {"RON": 6000}
    # Until the fourth day the balance of nothing may only be older than the bill.
    for _ in range(2):
        world.shows([new], 0)
        assert world.owed() == {"RON": 6000}
    world.shows([new], 0, days=2)
    world.assert_fine({})
    assert world.open_rows() == []


def test_a_sign_in_with_another_service_selected_adds_nothing(world: World) -> None:
    old = world.issued("1", 50, ago=40)
    world.shows([old], 50)
    owed = world.owed()
    assert [(m.connector, m.number) for m in world.overview().missing] == [("vodafone", "3444")]
    # A new sign-in while TV is selected: the session answers for that account.
    stored = world.vault.load(world.account, "session")
    assert stored is not None
    world.vault.store(world.account, "session", stored | {"account": OTHER})
    world.site.account = OTHER
    assert world.check() is RunOutcome.FAILED
    (account,) = world.repo.list_accounts()
    assert account.state is AccountState.ACTION_REQUIRED
    assert [item.provider_location_id for item in world.repo.list_locations()] == [ACCOUNT]
    assert world.owed() == owed
