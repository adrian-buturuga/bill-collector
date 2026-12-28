import json
from collections.abc import Iterator
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event

from bill_collector.domain.bills import Amounts, BillFacts, BillStatus, DueGroup, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.overview import (
    BillRow,
    Completeness,
    Dismissal,
    HouseholdOverview,
    LocationView,
    NextStep,
    build_overview,
    dismissal_mark,
    location_view,
    month_view,
    stop_counting,
)
from bill_collector.storage.repo import (
    Account,
    AccountState,
    Dismissed,
    NotFoundError,
    Repo,
    RunOutcome,
    open_database,
)

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = open_database(tmp_path)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine: Engine) -> Repo:
    return Repo(engine)


def ron(minor: int) -> Money:
    return Money(minor, "RON")


def fact(
    bill_id: str,
    remaining: Money | None,
    due: date | None = date(2026, 12, 28),
    *,
    issued: date | None = None,
) -> BillFacts:
    return BillFacts(bill_id, None, issued, due, remaining, remaining)


def place(name: str, *bills: BillFacts, balance: Money | None = None) -> LocationFacts:
    return LocationFacts(name, name, bills, balance)


SETTLED = place("a", balance=ron(0))


def add_account(repo: Repo, household_id: str, label: str = "Engie") -> Account:
    return repo.add_account(household_id, "simulated", label)


def run(
    repo: Repo,
    account: Account,
    ago: timedelta = timedelta(),
    outcome: RunOutcome = RunOutcome.OK,
    category: str | None = None,
) -> None:
    run_id = repo.start_run(account.id, NOW - ago)
    repo.finish_run(run_id, outcome, category, 0, NOW - ago)


def connected(
    repo: Repo, household_id: str, *places: LocationFacts, label: str = "Engie"
) -> Account:
    """An account that was just checked successfully."""
    account = add_account(repo, household_id, label)
    repo.save_locations(account.id, places, NOW)
    run(repo, account)
    repo.set_state(account.id, AccountState.OK)
    return account


def only(repo: Repo, now: datetime = NOW) -> HouseholdOverview:
    (household,) = build_overview(repo, now).households
    return household


def ids(rows: tuple[BillRow, ...] | list[BillRow]) -> list[str]:
    return [row.location_label for row in rows]


def test_household_totals_add_up_to_the_overall_total(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    connected(repo, home.id, place("a", fact("1", ron(1000))))
    connected(repo, parents.id, place("b", fact("2", ron(250), date(2026, 12, 1))))

    overview = build_overview(repo, NOW)

    assert [h.slug for h in overview.households] == ["home", "parents"]
    assert [h.amounts.due_now for h in overview.households] == [{"RON": 1000}, {"RON": 250}]
    assert overview.total.due_now == {"RON": 1250}
    assert overview.total.outstanding == {"RON": 250}
    assert overview.total.this_month == {"RON": 1000}
    assert overview.completeness is Completeness.COMPLETE


def test_one_account_counts_separately_in_two_households(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    account = connected(
        repo, home.id, place("a", fact("1", ron(1000))), place("b", fact("2", ron(70)))
    )
    moved = next(item for item in repo.list_locations() if item.label == "b")
    repo.assign_location(moved.id, parents.id)

    first, second = build_overview(repo, NOW).households

    assert [a.id for a in first.accounts] == [a.id for a in second.accounts] == [account.id]
    assert [loc.label for loc in first.accounts[0].locations] == ["a"]
    assert [loc.label for loc in second.accounts[0].locations] == ["b"]
    assert first.accounts[0].amounts.due_now == first.amounts.due_now == {"RON": 1000}
    assert second.accounts[0].amounts.due_now == second.amounts.due_now == {"RON": 70}
    assert ids(first.bills) == ["a"]
    assert ids(second.bills) == ["b"]
    assert second.bills[0].household_slug == "parents"


def test_shared_account_is_counted_once_overall(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    account = add_account(repo, home.id)
    repo.save_locations(account.id, [place("a"), place("b")], NOW)
    repo.assign_location(repo.list_locations()[0].id, parents.id)

    overview = build_overview(repo, NOW)

    assert overview.never_succeeded_accounts == 1
    assert [h.never_succeeded_accounts for h in overview.households] == [1, 1]


def test_failing_account_keeps_amounts_and_makes_only_its_household_stale(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    old = add_account(repo, home.id)
    repo.save_locations(old.id, [place("a", fact("1", ron(1000)))], NOW)
    run(repo, old, timedelta(hours=49))
    run(repo, old, outcome=RunOutcome.FAILED, category="provider_unavailable")
    repo.set_state(old.id, AccountState.FAILING)
    connected(repo, parents.id, place("b", fact("2", ron(5))))

    overview = build_overview(repo, NOW)
    first, second = overview.households

    assert first.amounts.due_now == {"RON": 1000}
    assert first.completeness is Completeness.STALE
    assert second.completeness is Completeness.COMPLETE
    assert overview.completeness is Completeness.STALE
    assert overview.stale_accounts == first.stale_accounts == 1
    assert second.stale_accounts == 0
    (account,) = first.accounts
    assert account.last_success == NOW - timedelta(hours=49)
    assert account.next_step is NextStep.WAIT
    assert account.last_error == "provider_unavailable"


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (timedelta(hours=48), Completeness.COMPLETE),
        (timedelta(hours=48, seconds=1), Completeness.STALE),
        (-timedelta(days=1), Completeness.COMPLETE),
        (-timedelta(days=1, seconds=1), Completeness.STALE),
    ],
)
def test_age_limits(repo: Repo, ago: timedelta, expected: Completeness) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    repo.save_locations(account.id, [SETTLED], NOW)
    run(repo, account, ago)

    assert only(repo).completeness is expected


def test_a_new_success_replaces_one_from_a_wrong_clock(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    repo.save_locations(account.id, [SETTLED], NOW)
    run(repo, account, -timedelta(days=400))
    run(repo, account)

    assert only(repo).completeness is Completeness.COMPLETE
    assert only(repo).accounts[0].last_success == NOW


def test_partial_runs_do_not_refresh_the_age_however_many(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    repo.save_locations(account.id, [SETTLED], NOW)
    run(repo, account, timedelta(hours=60))
    for hour in range(30, 0, -1):
        run(repo, account, timedelta(hours=hour), RunOutcome.PARTIAL)

    # Old, and something may be missing on top of that: the worse of the two is said.
    assert only(repo).completeness is Completeness.INCOMPLETE
    (view,) = only(repo).accounts
    assert view.stale and view.partial
    assert view.last_success == NOW - timedelta(hours=60)


def test_account_that_never_succeeded_makes_household_incomplete(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("a", fact("1", ron(10))))
    broken = add_account(repo, home.id, "PPC")
    run(repo, broken, outcome=RunOutcome.PARTIAL)

    overview = build_overview(repo, NOW)

    assert overview.completeness is Completeness.INCOMPLETE
    assert only(repo).completeness is Completeness.INCOMPLETE
    assert overview.never_succeeded_accounts == 1
    assert overview.total.due_now == {"RON": 10}


def test_incomplete_outranks_stale(repo: Repo) -> None:
    home = repo.add_household("Home")
    old = add_account(repo, home.id)
    run(repo, old, timedelta(days=5))
    add_account(repo, home.id, "PPC")

    assert only(repo).completeness is Completeness.INCOMPLETE
    assert only(repo).stale_accounts == 1


def test_unknown_amount_makes_household_incomplete(repo: Repo) -> None:
    connected(repo, repo.add_household("Home").id, place("a", fact("1", None)))

    household = only(repo)

    assert household.completeness is Completeness.INCOMPLETE
    assert household.accounts[0].completeness is Completeness.INCOMPLETE
    assert household.unknown_bills == 1
    assert household.never_succeeded_accounts == 0
    assert build_overview(repo, NOW).unknown_bills == 1


@pytest.mark.parametrize(
    ("balance", "mismatch", "expected"),
    [
        (ron(99), True, Completeness.COMPLETE),
        (ron(100), False, Completeness.COMPLETE),
        # Up to here the balance may still include the bill marked as paid.
        (ron(140), False, Completeness.COMPLETE),
        (ron(141), True, Completeness.INCOMPLETE),
        (Money(1, "EUR"), True, Completeness.INCOMPLETE),
    ],
)
def test_a_balance_above_the_bills_is_incomplete(
    repo: Repo, balance: Money, mismatch: bool, expected: Completeness
) -> None:
    bills = (fact("1", ron(100)), fact("2", ron(40)))
    connected(repo, repo.add_household("Home").id, place("a", *bills, balance=balance))
    [marked] = [bill for bill in repo.list_bills() if bill.provider_bill_id == "2"]
    repo.set_manual_paid(marked.id, True, NOW)

    household = only(repo)

    assert household.amounts.mismatch is mismatch
    assert household.amounts.due_now == {"RON": 100}
    assert household.completeness is expected
    assert household.accounts[0].locations[0].balance_unexplained is (
        expected is Completeness.INCOMPLETE
    )


@pytest.mark.parametrize(("balance", "complete"), [(10000, False), (25000, True)])
def test_a_balance_that_has_not_caught_up_with_a_changed_total(
    repo: Repo, balance: int, complete: bool
) -> None:
    account = connected(repo, repo.add_household("Home").id, place("a", fact("1", ron(10000))))
    grown = replace(fact("1", None), total=ron(25000))
    repo.save_locations(account.id, [place("a", grown, balance=ron(balance))], NOW)

    household = only(repo)

    assert household.amounts.outstanding == {"RON": balance}
    assert household.amounts.incomplete is not complete
    expected = Completeness.COMPLETE if complete else Completeness.INCOMPLETE
    assert household.completeness is expected


@pytest.mark.parametrize(("balance", "mismatch"), [(12000, False), (15000, True)])
def test_a_marked_bill_of_unknown_amount_explains_a_balance_up_to_its_total(
    repo: Repo, balance: int, mismatch: bool
) -> None:
    unknown = replace(fact("1", None), total=ron(12000))
    connected(repo, repo.add_household("Home").id, place("a", unknown, balance=ron(balance)))
    repo.set_manual_paid(repo.list_bills()[0].id, True, NOW)

    household = only(repo)

    assert household.amounts.mismatch is mismatch
    assert household.completeness is (
        Completeness.INCOMPLETE if mismatch else Completeness.COMPLETE
    )


def told(repo: Repo, *reports: LocationFacts) -> HouseholdOverview:
    """What is shown after these reports of one place, one after the other."""
    account = connected(repo, repo.add_household("Home").id, reports[0])
    for report in reports[1:]:
        repo.save_locations(account.id, [report], NOW)
    return only(repo)


def billed(
    total: int, remaining: int | None = None, *, name: str = "a", paid: bool = False
) -> BillFacts:
    amount = None if remaining is None else ron(remaining)
    return replace(fact(name, amount), total=ron(total), explicitly_paid=paid)


def test_a_bill_never_given_with_a_total_above_the_balance_is_complete(repo: Repo) -> None:
    household = told(repo, place("a", billed(250), balance=ron(100)))

    assert not household.amounts.incomplete
    assert household.completeness is Completeness.COMPLETE


def test_a_raised_bill_is_not_hidden_by_another_one(repo: Repo) -> None:
    other = billed(150, name="b")
    household = told(
        repo,
        place("a", billed(100), other, balance=ron(250)),
        place("a", billed(250), other, balance=ron(250)),
    )

    assert household.amounts.due_now == {"RON": 250}
    assert household.completeness is Completeness.INCOMPLETE


@pytest.mark.parametrize(
    "reports",
    [
        # Raised as it is called paid, and "paid" is taken back.
        [(billed(100, 100), 100), (billed(250, paid=True), 100), (billed(250), 100)],
        # Raised, then called paid, and "paid" is taken back.
        [(billed(100, 0), 0), (billed(250), 0), (billed(250, paid=True), 0), (billed(250), 0)],
    ],
    ids=["raised as paid", "paid after the raise"],
)
def test_the_warning_returns_when_paid_is_taken_back(
    repo: Repo, reports: list[tuple[BillFacts, int]]
) -> None:
    facts = [place("a", bill, balance=ron(balance)) for bill, balance in reports]
    account = connected(repo, repo.add_household("Home").id, facts[0])
    for report in facts[1:]:
        repo.save_locations(account.id, [report], NOW)
        # Nothing is flagged because of a bill that is paid.
        if report.bills[0].explicitly_paid:
            assert not only(repo).amounts.incomplete

    assert only(repo).amounts.incomplete
    assert only(repo).completeness is Completeness.INCOMPLETE


def vanished_and_current(repo: Repo, vanished: LocationFacts) -> None:
    """One account, checked just now, that last reported one of its places 60 days ago."""
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    repo.save_locations(account.id, [vanished], NOW - timedelta(days=60))
    repo.save_locations(account.id, [place("current", fact("2", ron(5)))], NOW)
    run(repo, account)
    repo.set_state(account.id, AccountState.OK)


@pytest.mark.parametrize(
    "vanished",
    [
        place("gone", balance=ron(40000)),
        place("gone", fact("1", ron(10))),
        place("gone", fact("1", ron(10), date(2027, 3, 1))),
        place("gone", fact("1", None)),
    ],
    ids=["balance", "bill", "upcoming-bill", "unknown-bill"],
)
def test_a_vanished_location_that_owes_makes_totals_old(
    repo: Repo, vanished: LocationFacts
) -> None:
    vanished_and_current(repo, vanished)

    overview = build_overview(repo, NOW)
    (household,) = overview.households
    (account,) = household.accounts
    current, gone = account.locations

    assert (current.stale, gone.stale) == (False, True)
    assert current.last_reported_at == NOW
    assert gone.last_reported_at == NOW - timedelta(days=60)
    # An unknown amount is worse than an old one.
    expected = Completeness.INCOMPLETE if household.unknown_bills else Completeness.STALE
    assert account.completeness is household.completeness is overview.completeness is expected
    assert not account.stale and overview.stale_accounts == 0


@pytest.mark.parametrize("balance", [ron(0), ron(-3)])
def test_a_vanished_location_with_a_kept_balance_of_nothing_is_not_old_data(
    repo: Repo, balance: Money
) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    # Given once, then left out of the last report that names the address.
    repo.save_locations(account.id, [place("gone", balance=balance)], NOW - timedelta(days=60))
    repo.save_locations(account.id, [place("gone")], NOW - timedelta(days=50))
    repo.save_locations(account.id, [place("here", balance=ron(0))], NOW)
    run(repo, account)
    repo.set_state(account.id, AccountState.OK)

    gone, _ = only(repo).accounts[0].locations

    assert gone.vanished and gone.balance_from is not None
    assert gone.old_since is None
    assert only(repo).completeness is Completeness.COMPLETE


@pytest.mark.parametrize(
    "vanished",
    [place("gone", fact("1", ron(0))), place("gone", balance=ron(-3))],
    ids=["paid-bill", "credit"],
)
def test_a_vanished_location_that_owes_nothing_is_only_flagged(
    repo: Repo, vanished: LocationFacts
) -> None:
    vanished_and_current(repo, vanished)

    overview = build_overview(repo, NOW)
    current, gone = only(repo).accounts[0].locations

    assert (current.stale, gone.stale) == (False, True)
    assert overview.completeness is only(repo).completeness is Completeness.COMPLETE


def test_a_vanished_location_of_which_nothing_was_known_stays_incomplete(repo: Repo) -> None:
    vanished_and_current(repo, place("gone"))

    _, gone = only(repo).accounts[0].locations

    assert gone.stale and gone.nothing_known
    assert only(repo).completeness is Completeness.INCOMPLETE


@pytest.mark.parametrize(
    ("ago", "stale"),
    [
        (timedelta(hours=48), False),
        (timedelta(hours=48, seconds=1), True),
        (-timedelta(days=1), False),
        (-timedelta(days=1, seconds=1), True),
    ],
)
def test_location_age_limits(repo: Repo, ago: timedelta, stale: bool) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    repo.save_locations(account.id, [place("a", fact("1", ron(1)))], NOW - ago)
    run(repo, account)

    assert only(repo).accounts[0].locations[0].stale is stale
    assert only(repo).completeness is (Completeness.STALE if stale else Completeness.COMPLETE)


def test_a_bill_missing_from_the_latest_report_is_marked_and_still_counted(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    both = place("a", fact("gone", ron(10)), fact("kept", ron(5)))
    repo.save_locations(account.id, [both], NOW - timedelta(hours=1))
    repo.save_locations(account.id, [place("a", fact("kept", ron(5)))], NOW)
    run(repo, account)

    household = only(repo)
    listed = {row.total: row.no_longer_listed for row in household.bills}
    in_month = month_view(repo, 2026, 12, None, now=NOW)

    assert listed == {ron(10): True, ron(5): False}
    assert {row.total: row.no_longer_listed for row in in_month} == listed
    assert household.amounts.due_now == {"RON": 15}
    assert household.completeness is Completeness.COMPLETE


def test_a_partial_check_is_visible_while_the_total_is_still_fresh(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    account = connected(repo, home.id, SETTLED, place("b"))
    repo.assign_location(repo.list_locations()[1].id, parents.id)
    run(repo, account, outcome=RunOutcome.PARTIAL)
    repo.set_state(account.id, AccountState.FAILING)
    connected(repo, home.id, place("c", balance=ron(0)), label="PPC")
    add_account(repo, parents.id, "Digi")

    overview = build_overview(repo, NOW)
    first, second = overview.households

    assert [a.last_outcome for a in first.accounts] == [RunOutcome.PARTIAL, RunOutcome.OK]
    assert [a.last_outcome for a in second.accounts] == [None, RunOutcome.PARTIAL]
    assert (first.accounts_not_ok, second.accounts_not_ok) == (1, 2)
    assert overview.accounts_not_ok == 2
    assert first.completeness is Completeness.INCOMPLETE


def test_no_accounts_is_neither_complete_nor_incomplete(repo: Repo) -> None:
    empty = build_overview(repo, NOW)
    assert empty.households == ()
    assert empty.completeness is None
    assert empty.total.due_now == {}

    repo.add_household("Home")

    assert build_overview(repo, NOW).completeness is None
    assert only(repo).completeness is None


def test_account_without_locations_in_a_household_is_not_covered_by_it(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    account = add_account(repo, home.id)
    repo.save_locations(account.id, [place("a")], NOW)
    repo.assign_location(repo.list_locations()[0].id, parents.id)

    first, second = build_overview(repo, NOW).households

    assert (first.accounts, first.completeness) == ((), None)
    assert second.completeness is Completeness.INCOMPLETE


@pytest.mark.parametrize(
    ("state", "step"),
    [
        (AccountState.OK, NextStep.NONE),
        (AccountState.ACTION_REQUIRED, NextStep.SIGN_IN),
        (AccountState.INVALID_CREDENTIALS, NextStep.CHECK_CREDENTIALS),
        (AccountState.FAILING, NextStep.WAIT),
        (AccountState.NEW, NextStep.FIRST_CHECK),
    ],
)
def test_next_step(repo: Repo, state: AccountState, step: NextStep) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    repo.set_state(account.id, state)

    assert only(repo).accounts[0].next_step is step


def test_first_check_is_the_step_until_a_check_gets_somewhere(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    run(repo, account, timedelta(hours=1), RunOutcome.INTERRUPTED)

    assert only(repo).accounts[0].next_step is NextStep.FIRST_CHECK
    assert only(repo).accounts[0].last_outcome is RunOutcome.INTERRUPTED

    run_id = repo.start_run(account.id, NOW)

    assert only(repo).accounts[0].next_step is NextStep.NONE
    assert only(repo).accounts[0].last_outcome is RunOutcome.INTERRUPTED

    repo.finish_run(run_id, RunOutcome.PARTIAL, None, 0, NOW)

    assert only(repo).accounts[0].next_step is NextStep.NONE


def test_an_interrupted_run_does_not_hide_the_last_error(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)
    run(repo, account, timedelta(hours=1), RunOutcome.FAILED, "blocked")
    run(repo, account, outcome=RunOutcome.INTERRUPTED)

    assert only(repo).accounts[0].last_error == "blocked"


def test_open_bills_are_most_urgent_first_and_paid_ones_left_out(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(
        repo,
        home.id,
        place("unknown", fact("1", None, date(2026, 1, 1))),
        place("later", fact("2", ron(1), date(2027, 2, 1))),
        place("soon", fact("3", ron(1), date(2026, 12, 23))),
        place("no-date", fact("4", ron(1), None)),
        place("late", fact("5", ron(1), date(2026, 12, 2))),
        place("later-still", fact("6", ron(1), date(2026, 11, 2))),
        place("paid", fact("7", ron(0))),
        place("by-hand", fact("8", ron(9))),
    )
    by_hand = next(b for b in repo.list_bills() if b.provider_bill_id == "8")
    repo.set_manual_paid(by_hand.id, True, NOW)

    household = only(repo)

    assert ids(household.bills) == ["later-still", "late", "no-date", "soon", "later", "unknown"]
    assert household.amounts.outstanding == {"RON": 3}
    assert household.bills[3].status is BillStatus.UNPAID


def test_bill_row_says_everything_about_the_bill(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = connected(
        repo, home.id, place("a", fact("1", ron(10), issued=date(2026, 12, 2))), label="Digi"
    )
    (stored,) = repo.list_bills()

    assert only(repo).bills == (
        BillRow(
            bill_id=stored.id,
            household_slug="home",
            household_name="Home",
            account_id=account.id,
            account_label="Digi",
            connector="simulated",
            location_id=stored.location_id,
            location_label="a",
            status=BillStatus.UNPAID,
            total=ron(10),
            remaining=ron(10),
            issue_date=date(2026, 12, 2),
            due_date=date(2026, 12, 28),
            manually_paid=False,
            last_seen=NOW,
            no_longer_listed=False,
            remaining_from=None,
            counted=ron(10),
            group=DueGroup.THIS_MONTH,
        ),
    )


def test_visible_lines_add_up_to_the_total_of_every_location(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(
        repo,
        home.id,
        place(
            "bills",
            fact("1", ron(100), date(2026, 12, 1)),
            fact("2", ron(20)),
            fact("3", ron(3), date(2027, 1, 5)),
            fact("4", ron(-50)),
            fact("5", Money(7, "EUR")),
        ),
        place("balance-only", balance=ron(400)),
        place(
            "stands-in",
            fact("1", None),
            fact("2", ron(30)),
            fact("3", Money(8, "EUR")),
            balance=ron(500),
        ),
        place("balance-too-low", fact("1", None), fact("2", ron(30)), balance=ron(1)),
        place("credit", balance=ron(-20)),
        place("mismatch", fact("1", ron(60)), balance=ron(90)),
    )

    (account,) = only(repo).accounts

    for location in account.locations:
        for group in DueGroup:
            lines = [(row.counted, row.group) for row in location.bills]
            if location.balance_counted is not None:
                lines.append((location.balance_counted, DueGroup.OUTSTANDING))
            added: dict[str, int] = {}
            for amount, its_group in lines:
                if amount is not None and its_group is group:
                    added[amount.currency] = added.get(amount.currency, 0) + amount.minor
            assert added == getattr(location.amounts, group.value), (location.label, group)
    by_label = {location.label: location for location in account.locations}
    assert by_label["stands-in"].balance_counted == ron(500)
    assert by_label["balance-only"].balance_counted == ron(400)
    assert by_label["balance-too-low"].balance_counted is None
    assert by_label["mismatch"].balance_counted is None
    assert by_label["mismatch"].balance == ron(90)
    assert by_label["mismatch"].last_reported_at == NOW
    assert by_label["credit"].balance == ron(-20)


def test_month_view_includes_paid_bills_and_keeps_currencies_apart(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(
        repo,
        home.id,
        place(
            "a",
            fact("1", ron(0), date(2026, 11, 30)),
            fact("2", ron(10), date(2026, 12, 1)),
            fact("3", ron(0), date(2026, 12, 2)),
            fact("4", Money(5, "EUR"), date(2026, 12, 3)),
            fact("5", ron(1), date(2027, 1, 1)),
        ),
    )

    rows = month_view(repo, 2026, 12, None, now=NOW)

    assert [(row.total, row.status) for row in rows] == [
        (ron(10), BillStatus.OVERDUE),
        (ron(0), BillStatus.PAID),
        (Money(5, "EUR"), BillStatus.OVERDUE),
    ]


def test_month_view_places_bills_without_a_due_date(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    # Just after midnight on 1 December in Bucharest, still November in UTC.
    seen = datetime(2026, 11, 30, 22, 30, tzinfo=UTC)
    repo.save_locations(
        account.id,
        [
            place("seen", fact("1", ron(1), None)),
            place("issued", fact("2", ron(1), None, issued=date(2026, 12, 9))),
            place("issued-before", fact("3", ron(1), None, issued=date(2026, 11, 9))),
            place("dated", fact("4", ron(1), date(2026, 12, 31))),
        ],
        seen,
    )

    december = month_view(repo, 2026, 12, None, now=NOW)
    november = month_view(repo, 2026, 11, None, now=NOW)

    assert ids(december) == ["dated", "issued", "seen"]
    assert ids(november) == ["issued-before"]


def test_month_view_orders_by_due_date_then_account(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("z", fact("1", ron(1))), label="Vodafone")
    connected(repo, home.id, place("d", fact("1", ron(1))), label="Digi")
    connected(repo, home.id, place("e", fact("1", ron(1), date(2026, 12, 1))), label="Engie")

    assert ids(month_view(repo, 2026, 12, None, now=NOW)) == ["e", "d", "z"]


def test_household_filter(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Părinți")
    connected(repo, home.id, place("a", fact("1", ron(1000))))
    connected(repo, parents.id, place("b", fact("2", ron(7))))
    add_account(repo, home.id, "PPC")

    overview = build_overview(repo, NOW, "parinti")

    assert [h.name for h in overview.households] == ["Părinți"]
    assert overview.total.due_now == {"RON": 7}
    assert overview.completeness is Completeness.COMPLETE
    assert overview.never_succeeded_accounts == 0
    assert ids(month_view(repo, 2026, 12, "parinti", now=NOW)) == ["b"]


def test_unknown_household_is_not_found(repo: Repo) -> None:
    with pytest.raises(NotFoundError):
        build_overview(repo, NOW, "nowhere")
    with pytest.raises(NotFoundError):
        month_view(repo, 2026, 12, "nowhere", now=NOW)


def test_month_view_refuses_a_month_that_does_not_exist(repo: Repo) -> None:
    with pytest.raises(ValueError, match="month"):
        month_view(repo, 2026, 13, None, now=NOW)


def test_month_view_uses_the_current_time_by_default(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("a", fact("1", ron(1), date(2000, 1, 1))))

    assert month_view(repo, 2000, 1, None)[0].status is BillStatus.OVERDUE


def test_today_is_the_date_in_bucharest(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("a", fact("1", ron(1), date(2026, 12, 23))))

    late = datetime(2026, 12, 23, 22, 30, tzinfo=UTC)

    assert only(repo, late).bills[0].status is BillStatus.OVERDUE


def test_result_is_frozen_and_ready_for_json(repo: Repo) -> None:
    connected(repo, repo.add_household("Home").id, place("a", fact("1", ron(1))))
    overview = build_overview(repo, NOW)

    json.dumps(asdict(overview), default=lambda value: value.isoformat())
    field = "completeness"
    with pytest.raises(FrozenInstanceError):
        setattr(overview, field, None)


def test_location_names_stay_out_of_reprs(repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("Strada Exemplu", fact("1", ron(1))))

    assert "Strada Exemplu" not in repr(build_overview(repo, NOW))
    assert "Strada Exemplu" not in repr(month_view(repo, 2026, 12, None, now=NOW))


def statements(engine: Engine) -> list[str]:
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen


def test_number_of_queries_does_not_grow_with_the_data(engine: Engine, repo: Repo) -> None:
    home = repo.add_household("Home")
    connected(repo, home.id, place("a", fact("1", ron(1))))
    seen = statements(engine)
    build_overview(repo, NOW)
    few = len(seen)
    for label in ("b", "c", "d"):
        connected(repo, home.id, place(label, fact("1", ron(1)), fact("2", ron(2))))
    seen.clear()

    build_overview(repo, NOW)

    assert len(seen) == few


def test_a_check_finishing_meanwhile_does_not_mix_into_the_totals(
    engine: Engine, repo: Repo
) -> None:
    home = repo.add_household("Home")
    account = connected(repo, home.id, place("a", fact("1", ron(100))))
    pending = [[place("a", fact("1", ron(999)), fact("2", ron(1)))]]

    def check_finishes(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if pending and "FROM household" in statement:
            repo.save_locations(account.id, pending.pop(), NOW)

    event.listen(engine, "after_cursor_execute", check_finishes)

    during = build_overview(repo, NOW)

    assert not pending
    assert during.total.due_now == {"RON": 100}
    assert build_overview(repo, NOW).total.due_now == {"RON": 1000}


# Addresses and balances the owner no longer wants counted


def seen(
    repo: Repo,
    account: Account,
    ago: timedelta,
    *places: LocationFacts,
    outcome: RunOutcome = RunOutcome.OK,
) -> None:
    """A check that long ago which reported these addresses."""
    repo.save_locations(account.id, places, NOW - ago)
    run(repo, account, ago, outcome)


def view_of(repo: Repo, label: str, now: datetime = NOW) -> LocationView:
    return next(
        location
        for household in build_overview(repo, now).households
        for account in household.accounts
        for location in account.locations
        if location.label == label
    )


def stop(repo: Repo, label: str, what: Dismissed, now: datetime = NOW) -> Dismissal:
    view = view_of(repo, label, now)
    return stop_counting(repo, view.id, what, dismissal_mark(view, what), now)


DAY = timedelta(days=1)
OLD = place("old", fact("1", ron(100)), fact("2", None))
NEW = place("new", fact("1", ron(100)))


def moved(repo: Repo) -> Account:
    """An address whose ID the provider changed."""
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    repo.set_state(account.id, AccountState.OK)
    seen(repo, account, 3 * DAY, OLD)
    seen(repo, account, DAY, NEW)
    return account


def test_an_address_has_vanished_once_a_later_full_check_left_it_out(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    seen(repo, account, 3 * DAY, OLD, NEW)
    assert not view_of(repo, "old").vanished
    # Neither a check that failed, one that only read part, nor one under way tells.
    run(repo, account, 2 * DAY, RunOutcome.FAILED)
    run(repo, account, 2 * DAY, RunOutcome.INTERRUPTED)
    seen(repo, account, 2 * DAY, NEW, outcome=RunOutcome.PARTIAL)
    repo.start_run(account.id, NOW - DAY)
    assert not view_of(repo, "old").vanished
    seen(repo, account, DAY, NEW)
    assert view_of(repo, "old").vanished
    assert not view_of(repo, "new").vanished
    seen(repo, account, timedelta(hours=1), OLD, outcome=RunOutcome.PARTIAL)
    assert not view_of(repo, "old").vanished


def test_a_full_check_dated_ahead_makes_nothing_vanish(repo: Repo) -> None:
    moved(repo)
    assert not view_of(repo, "old", NOW - 2 * DAY).vanished
    assert view_of(repo, "old", NOW).vanished


def test_a_clock_set_back_during_a_check_makes_nothing_vanish(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    started = repo.start_run(account.id, NOW)
    repo.save_locations(account.id, [OLD], NOW - timedelta(minutes=1))
    repo.finish_run(started, RunOutcome.OK, None, 0, NOW + timedelta(seconds=1))
    assert not view_of(repo, "old").vanished


def test_only_what_the_provider_dropped_can_be_dismissed(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    seen(repo, account, 2 * DAY, place("a", fact("1", ron(100)), balance=ron(100)))
    assert stop(repo, "a", "location") is Dismissal.REFUSED
    assert stop(repo, "a", "balance") is Dismissal.REFUSED
    seen(repo, account, DAY, place("a", fact("1", ron(100))))
    assert stop(repo, "a", "location") is Dismissal.REFUSED
    assert stop(repo, "a", "balance") is Dismissal.DONE
    with pytest.raises(NotFoundError):
        stop_counting(repo, "nothing", "location", "", NOW)


def test_what_changed_since_it_was_shown_is_not_dismissed(repo: Repo) -> None:
    account = moved(repo)
    view = view_of(repo, "old")
    mark = dismissal_mark(view, "location")
    raised = place("old", fact("1", ron(900)))
    seen(repo, account, timedelta(hours=2), raised, outcome=RunOutcome.PARTIAL)
    seen(repo, account, timedelta(hours=1), NEW)
    assert stop_counting(repo, view.id, "location", mark, NOW) is Dismissal.CHANGED
    assert view_of(repo, "old").dismissed is None


def test_an_address_reported_again_meanwhile_is_not_dismissed(repo: Repo) -> None:
    account = moved(repo)
    view = view_of(repo, "old")
    mark = dismissal_mark(view, "location")
    seen(repo, account, timedelta(hours=1), OLD, outcome=RunOutcome.PARTIAL)
    assert stop_counting(repo, view.id, "location", mark, NOW) is Dismissal.REFUSED


def test_a_debt_is_counted_once_after_the_old_address_is_dismissed(repo: Repo) -> None:
    moved(repo)
    before = build_overview(repo, NOW)
    assert before.total.due_now == {"RON": 200}
    assert before.unknown_bills == 1
    assert before.completeness is Completeness.INCOMPLETE
    assert stop(repo, "old", "location") is Dismissal.DONE

    after = build_overview(repo, NOW)
    assert after.total.due_now == {"RON": 100}
    assert after.unknown_bills == 0
    assert after.completeness is Completeness.COMPLETE
    [household] = after.households
    assert household.amounts.due_now == {"RON": 100}
    assert household.unknown_bills == 0
    assert household.accounts[0].amounts.due_now == {"RON": 100}
    assert [row.location_label for row in household.bills] == ["new"]
    view = view_of(repo, "old")
    assert view.dismissed == "location"
    assert [(row.counted, row.not_counted) for row in view.bills] == [(None, True)] * 2
    assert {row.not_counted for row in month_view(repo, 2026, 12, None, now=NOW)} == {True, False}

    repo.set_dismissed(view.id, None)
    assert build_overview(repo, NOW).total.due_now == {"RON": 200}


def test_an_address_that_is_no_longer_counted_needs_no_attention(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    repo.set_state(account.id, AccountState.OK)
    # Disagreeing, unexplained and long gone; the other never gave anything.
    old = place("old", fact("1", ron(100)), balance=ron(900))
    seen(repo, account, 5 * DAY, old, place("empty"))
    seen(repo, account, timedelta(), NEW)
    assert stop(repo, "old", "location") is Dismissal.DONE
    assert stop(repo, "empty", "location") is Dismissal.DONE
    view = view_of(repo, "old")
    assert not (view.stale or view.nothing_known or view.balance_unexplained or view.old_since)
    assert not (view.amounts.mismatch or view.amounts.incomplete)
    assert build_overview(repo, NOW).completeness is Completeness.COMPLETE


def test_a_dismissed_balance_leaves_the_bills(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    repo.set_state(account.id, AccountState.OK)
    bills = (fact("1", ron(100)), fact("2", None))
    seen(repo, account, DAY, place("a", *bills, balance=ron(900)))
    seen(repo, account, timedelta(), place("a", *bills))
    assert build_overview(repo, NOW).total.due_now == {"RON": 900}
    assert stop(repo, "a", "balance") is Dismissal.DONE

    after = build_overview(repo, NOW)
    assert after.total.due_now == {"RON": 100}
    assert after.unknown_bills == 1
    assert after.completeness is Completeness.INCOMPLETE
    view = view_of(repo, "a")
    assert (view.dismissed, view.balance, view.balance_counted) == ("balance", ron(900), None)


def test_an_address_with_a_dismissed_balance_and_no_bills_is_not_paid(repo: Repo) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    repo.set_state(account.id, AccountState.OK)
    seen(repo, account, DAY, place("a", balance=ron(900)))
    seen(repo, account, timedelta(), place("a"))
    assert stop(repo, "a", "balance") is Dismissal.DONE
    assert view_of(repo, "a").nothing_known
    assert build_overview(repo, NOW).completeness is Completeness.INCOMPLETE


@pytest.mark.parametrize("ending", ["finished", "running", "interrupted"])
def test_a_clock_set_back_during_a_later_check_makes_nothing_vanish(
    repo: Repo, ending: str
) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    hour = timedelta(hours=1)
    seen(repo, account, 6 * hour, OLD, NEW)
    seen(repo, account, hour, NEW)
    # This one starts now, and reports the address after the clock went back three hours.
    later = repo.start_run(account.id, NOW)
    repo.save_locations(account.id, [OLD], NOW - 3 * hour)
    if ending == "finished":
        repo.finish_run(later, RunOutcome.PARTIAL, None, 0, NOW - 3 * hour)
    if ending == "interrupted":
        repo.interrupt_open_runs(NOW + hour)
    assert not view_of(repo, "old", NOW - hour / 2).vanished
    assert stop(repo, "old", "location", NOW - hour / 2) is Dismissal.REFUSED


@pytest.mark.parametrize("what", ["location", "balance"])
def test_asking_again_for_what_is_already_dismissed_succeeds(repo: Repo, what: Dismissed) -> None:
    home = repo.add_household("Home")
    account = add_account(repo, home.id)
    seen(repo, account, 3 * DAY, place("old", balance=ron(900)))
    seen(repo, account, 2 * DAY, place("old"), NEW)
    seen(repo, account, DAY, NEW)
    view = view_of(repo, "old")
    mark = dismissal_mark(view, what)
    assert stop_counting(repo, view.id, what, mark, NOW) is Dismissal.DONE
    assert stop_counting(repo, view.id, what, mark, NOW) is Dismissal.DONE
    assert view_of(repo, "old").dismissed == what


def test_a_dismissed_address_still_says_what_it_leaves_out(repo: Repo) -> None:
    moved(repo)
    assert stop(repo, "old", "location") is Dismissal.DONE
    view = view_of(repo, "old")
    assert view.left_out == {"RON": 100}
    assert view.left_out_unsure
    assert view_of(repo, "new").left_out is None


def test_a_lowered_balance_has_to_be_confirmed_again(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)

    def report(*places: LocationFacts, ago: int) -> None:
        now = NOW - timedelta(days=ago)
        repo.save_locations(account.id, places, now, unique_bill_ids=True)

    report(place("a", fact("1", ron(100)), balance=ron(150)), ago=2)
    report(place("a"), ago=1)
    records = repo.read_records()
    first = records.locations[0].id
    shown = dismissal_mark(location_view(records, first, NOW), "balance")
    report(place("b", fact("1", ron(100))), ago=0)

    assert stop_counting(repo, first, "balance", shown, NOW) is Dismissal.CHANGED
    view = location_view(repo.read_records(), first, NOW)
    assert view.balance == ron(50)
    assert stop_counting(repo, first, "balance", dismissal_mark(view, "balance"), NOW) is (
        Dismissal.DONE
    )


@pytest.mark.parametrize("marked", [False, True])
def test_a_bill_that_moves_takes_its_part_of_the_balance_along(repo: Repo, marked: bool) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    account = add_account(repo, home.id)

    def report(*places: LocationFacts, ago: int) -> None:
        now = NOW - timedelta(days=ago)
        repo.save_locations(account.id, places, now, unique_bill_ids=True)

    report(place("a", fact("1", ron(100)), balance=ron(100)), place("b", balance=ron(0)), ago=1)
    second = next(x for x in repo.list_locations() if x.provider_location_id == "b")
    repo.assign_location(second.id, parents.id)
    if marked:
        repo.set_manual_paid(repo.list_bills()[0].id, True, NOW - timedelta(days=1))
    report(place("b", fact("1", ron(100)), balance=ron(100)), ago=0)
    run(repo, account)

    totals = {x.name: x.amounts.due_now for x in build_overview(repo, NOW).households}
    assert totals == {"Home": {}, "Parents": {} if marked else {"RON": 100}}


def test_a_balance_above_0_is_not_forgotten_when_the_amounts_are_repeated(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)

    def report(*bills: BillFacts, balance: Money | None = None, ago: int) -> Amounts:
        seen = NOW - timedelta(hours=ago)
        repo.save_locations(account.id, [place("a", *bills, balance=balance)], seen)
        run(repo, account, timedelta(hours=ago))
        return only(repo).amounts

    first = fact("1", ron(100))
    assert report(first, balance=ron(140), ago=3).mismatch
    assert report(first, ago=2).mismatch
    assert only(repo).completeness is Completeness.INCOMPLETE
    after = report(first, fact("2", ron(60)), ago=1)
    assert after.due_now == {"RON": 160}
    assert after.mismatch


def test_the_rest_of_a_balance_is_not_forgotten_when_a_bill_comes_back(repo: Repo) -> None:
    account = add_account(repo, repo.add_household("Home").id)

    def report(*places: LocationFacts, ago: int) -> Amounts:
        seen = NOW - timedelta(hours=ago)
        repo.save_locations(account.id, places, seen, unique_bill_ids=True)
        run(repo, account, timedelta(hours=ago))
        return only(repo).amounts

    first = fact("1", ron(100))
    report(place("a", first, balance=ron(150)), ago=3)
    assert report(place("a"), place("b", first), ago=2).due_now == {"RON": 150}
    back = report(place("a", first), place("b"), ago=1)
    assert back.due_now == {"RON": 100}
    assert back.mismatch


# A check that did not read everything


def settled(repo: Repo, label: str = "Engie", name: str = "a") -> Account:
    return connected(repo, repo.list_households()[0].id, place(name, balance=ron(0)), label=label)


def completeness(repo: Repo, now: datetime = NOW) -> tuple[Completeness | None, ...]:
    """Of the overview, the household and its first account."""
    overview = build_overview(repo, now)
    (household,) = overview.households
    return overview.completeness, household.completeness, household.accounts[0].completeness


INCOMPLETE = (Completeness.INCOMPLETE,) * 3
COMPLETE = (Completeness.COMPLETE,) * 3


def test_a_partial_check_makes_the_totals_incomplete(repo: Repo) -> None:
    repo.add_household("Home")
    account = settled(repo)
    assert completeness(repo) == COMPLETE

    run(repo, account, outcome=RunOutcome.PARTIAL)

    assert completeness(repo) == INCOMPLETE
    assert only(repo).accounts[0].partial


@pytest.mark.parametrize("later", [RunOutcome.FAILED, RunOutcome.INTERRUPTED, None])
def test_only_a_successful_check_ends_it(repo: Repo, later: RunOutcome | None) -> None:
    repo.add_household("Home")
    account = settled(repo)
    run(repo, account, outcome=RunOutcome.PARTIAL)

    if later is None:
        repo.start_run(account.id, NOW)  # still running
    else:
        run(repo, account, outcome=later)

    assert completeness(repo) == INCOMPLETE

    run(repo, account)

    assert completeness(repo) == COMPLETE
    assert not only(repo).accounts[0].partial


@pytest.mark.parametrize("later", [RunOutcome.FAILED, RunOutcome.INTERRUPTED])
def test_other_checks_do_not_start_it(repo: Repo, later: RunOutcome) -> None:
    repo.add_household("Home")
    run(repo, settled(repo), outcome=later)

    assert completeness(repo) == COMPLETE


@pytest.mark.parametrize(
    ("first", "then", "expected"),
    [
        # A clock that was ahead: the order of the runs counts, not their times.
        ((-timedelta(days=400), RunOutcome.PARTIAL), (timedelta(), RunOutcome.OK), COMPLETE),
        ((-timedelta(days=400), RunOutcome.OK), (timedelta(), RunOutcome.PARTIAL), INCOMPLETE),
        # A clock set back between the two.
        ((timedelta(), RunOutcome.OK), (timedelta(hours=3), RunOutcome.PARTIAL), INCOMPLETE),
    ],
)
def test_the_order_of_the_runs_decides(
    repo: Repo,
    first: tuple[timedelta, RunOutcome],
    then: tuple[timedelta, RunOutcome],
    expected: tuple[Completeness, ...],
) -> None:
    repo.add_household("Home")
    account = settled(repo)
    for ago, outcome in (first, then):
        run(repo, account, ago, outcome)

    assert completeness(repo) == expected


def test_it_stays_incomplete_when_it_also_gets_old(repo: Repo) -> None:
    repo.add_household("Home")
    run(repo, settled(repo), outcome=RunOutcome.PARTIAL)

    later = NOW + timedelta(hours=49)

    assert completeness(repo, later) == INCOMPLETE
    assert only(repo, later).accounts[0].stale


@pytest.mark.parametrize("state", [AccountState.ACTION_REQUIRED, AccountState.INVALID_CREDENTIALS])
def test_a_paused_account_stays_incomplete(repo: Repo, state: AccountState) -> None:
    repo.add_household("Home")
    account = settled(repo)
    run(repo, account, outcome=RunOutcome.PARTIAL)
    repo.set_state(account.id, state)

    assert completeness(repo) == INCOMPLETE


@pytest.mark.parametrize("what", ["balance", "location"])
def test_a_dismissal_does_not_make_up_for_what_was_not_read(repo: Repo, what: Dismissed) -> None:
    repo.add_household("Home")
    account = connected(
        repo,
        repo.list_households()[0].id,
        place("a", balance=ron(0)),
        place("b", fact("1", ron(10)), balance=ron(10)),
    )
    # The next check reads not everything, and leaves out the second address.
    repo.save_locations(account.id, [place("a", balance=ron(0))], NOW)
    run(repo, account, outcome=RunOutcome.PARTIAL)
    second = next(item for item in repo.list_locations() if item.label == "b")
    repo.set_dismissed(second.id, what)

    assert completeness(repo) == INCOMPLETE


def test_another_account_is_not_affected(repo: Repo) -> None:
    repo.add_household("Home")
    run(repo, settled(repo), outcome=RunOutcome.PARTIAL)
    settled(repo, "PPC", "b")

    first, second = only(repo).accounts

    assert (first.completeness, second.completeness) == (
        Completeness.INCOMPLETE,
        Completeness.COMPLETE,
    )


# Services of a login that no account has


def reading(
    repo: Repo, household_id: str, number: str, *others: str, connector: str = "vodafone"
) -> Account:
    account = repo.add_account(household_id, connector, number)
    repo.save_locations(
        account.id,
        [place(number, balance=ron(0))],
        NOW,
        unique_locations=True,
        service=number,
        other_accounts=others,
    )
    run(repo, account)
    repo.set_state(account.id, AccountState.OK)
    return account


def missing(repo: Repo, slug: str | None = None) -> list[tuple[str, str]]:
    found = build_overview(repo, NOW, slug).missing
    return [(item.connector, item.number) for item in found]


def test_a_service_no_account_has_is_missing_once(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    empty = repo.add_household("Empty")
    reading(repo, home.id, "700111111", "700333333")
    reading(repo, parents.id, "700222222", "700333333", "700111111")
    assert missing(repo) == [("vodafone", "3333")]
    assert missing(repo, home.slug) == missing(repo, parents.slug) == [("vodafone", "3333")]
    assert missing(repo, empty.slug) == []
    # Connected in any household, it is missing no more.
    reading(repo, empty.id, "700333333")
    assert missing(repo) == []


def test_a_missing_service_shows_where_the_account_that_told_it_is(repo: Repo) -> None:
    home, parents = repo.add_household("Home"), repo.add_household("Parents")
    told = reading(repo, home.id, "700111111", "700333333")
    reading(repo, parents.id, "700222222")
    assert missing(repo, parents.slug) == []
    # A number of another provider is not this one.
    reading(repo, parents.id, "700333333", connector="simulated")
    assert missing(repo, home.slug) == [("vodafone", "3333")]
    before = build_overview(repo, NOW)
    repo.delete_account(told.id)
    assert missing(repo) == [] and before.completeness is Completeness.COMPLETE
