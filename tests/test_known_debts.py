"""Whatever happens during the checks, a debt the provider has reported is never lost.

Random sequences of checks go through the runner and the database. The test keeps nothing but
the raw reports and the owner's marks. What is known is worked out from all of them each time,
without a state that is carried along as in the database, and the overview is compared with it.
"""

import asyncio
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from bill_collector.attempts import Attempts
from bill_collector.connectors.base import (
    Challenge,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Manifest,
    Reply,
    Session,
    Snapshot,
)
from bill_collector.connectors.registry import Registry
from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.overview import (
    AccountView,
    Completeness,
    LocationView,
    Overview,
    build_overview,
)
from bill_collector.runner import Runner
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import Vault
from bill_collector.web.present import due_text

START = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
LIMIT = timedelta(hours=48)
LOCATIONS = ("one", "two")
BILLS = ("a", "b", "c")
CURRENCIES = ("RON", "EUR")


@dataclass(frozen=True)
class Check:
    """What one check reports, or ``None`` if it fails, and how long after the last one."""

    after: timedelta
    locations: tuple[LocationFacts, ...] | None
    complete: bool


@dataclass(frozen=True)
class Mark:
    """The owner says that a known bill is paid, or takes that back; which one wraps around."""

    which: int
    paid: bool


@dataclass(frozen=True)
class Again:
    """The last answer once more, except for the amounts named here in all its bills or places.

    Unrelated random reports rarely tell a story about one and the same bill.
    """

    after: timedelta
    complete: bool
    changes: dict[str, Any]
    paid: bool

    def following(self, last: Check) -> Check:
        """The report in full."""
        amounts = {name: value for name, value in self.changes.items() if name != "balance"}
        moved = {name: value for name, value in self.changes.items() if name == "balance"}
        locations = tuple(
            replace(
                place,
                bills=tuple(
                    replace(item, explicitly_paid=self.paid, **amounts) for item in place.bills
                ),
                **moved,
            )
            for place in last.locations or ()
        )
        return Check(self.after, locations, self.complete)


type Step = Check | Again | Mark


type Standing = Money | Literal["paid"] | None


def named_total(reports: Sequence[BillFacts]) -> Money | None:
    """The last total the provider named."""
    return next((item.total for item in reversed(reports) if item.total is not None), None)


def left_to_pay(reports: Sequence[BillFacts]) -> Standing:
    """What the provider's own words, read from the last back to the first, say is left.

    The last word on it counts, unless the provider took it back: by naming another total
    since, or by no longer saying "paid" where that was all it had said.
    """
    for index in reversed(range(len(reports))):
        said, since = reports[index], reports[index + 1 :]
        if said.remaining is not None:
            total = named_total(reports[: index + 1]) or said.remaining
            taken_back = any(item.total not in (None, total) for item in since)
            return None if taken_back else said.remaining
        if said.explicitly_paid:
            return None if since else "paid"
    return None


@dataclass
class BillHistory:
    """The raw reports of a bill, and how many there were when the owner marked it, if so."""

    reports: list[BillFacts] = field(default_factory=list)
    times: list[datetime] = field(default_factory=list)
    marked_after: int | None = None

    @property
    def is_marked(self) -> bool:
        """The mark holds until the provider reports something that it was not made against."""
        if self.marked_after is None:
            return False
        return not any(map(self._ends_mark, range(self.marked_after, len(self.reports))))

    def _ends_mark(self, index: int) -> bool:
        before, new = self.reports[:index], self.reports[index]
        if new.remaining is None:
            return self._grows(index)
        if new.remaining != left_to_pay(before):
            return True
        known = named_total(before)
        return known is not None and new.total not in (None, known)

    def _grows(self, index: int) -> bool:
        """Whether this report names another total than what there was to compare it with."""
        before, total = self.reports[:index], self.reports[index].total
        basis = self._basis(before)
        return total is not None and basis is not None and total != basis

    @property
    def new_total(self) -> Money | None:
        """The total, if it changed and what is left of it has not been said since."""
        changed = False
        for index, item in enumerate(self.reports):
            if item.remaining is not None:
                changed = False
            elif self._grows(index):
                changed = True
        return named_total(self.reports) if changed else None

    @property
    def explained(self) -> Money | None:
        """What a balance may still include of this bill, once the owner has marked it."""
        if left_to_pay(self.reports) is None:
            return named_total(self.reports)
        return self.owed

    @staticmethod
    def _basis(reports: Sequence[BillFacts]) -> Money | None:
        standing = left_to_pay(reports)
        return named_total(reports) or (standing if isinstance(standing, Money) else None)

    @property
    def owed(self) -> Money | None:
        """The amount left to pay as last given, 0 included, if there is one."""
        standing = left_to_pay(self.reports)
        return standing if isinstance(standing, Money) else None

    @property
    def is_unknown(self) -> bool:
        return left_to_pay(self.reports) is None

    @property
    def given(self) -> datetime:
        """When the provider last said how much is left."""
        pairs = zip(self.reports, self.times, strict=True)
        return max(at for item, at in pairs if item.remaining is not None)

    @property
    def grew_silently(self) -> bool:
        """The last report names another total than before, but not what is left, and no mark."""
        *before, last = self.reports
        said = last.remaining is not None or last.explicitly_paid
        changed = named_total(before) is not None and last.total not in (None, named_total(before))
        return changed and not said and self.marked_after != len(self.reports)


@dataclass
class LocationHistory:
    """The raw reports of a location and its bills."""

    bills: dict[str, BillHistory] = field(default_factory=dict)
    balances: list[tuple[Money, datetime]] = field(default_factory=list)
    reported: datetime = START

    def hear(self, facts: LocationFacts, now: datetime) -> None:
        self.reported = now
        if facts.balance is not None:
            self.balances.append((facts.balance, now))
        for item in facts.bills:
            history = self.bills.setdefault(item.provider_bill_id, BillHistory())
            history.reports.append(item)
            history.times.append(now)

    @property
    def open_bills(self) -> list[BillHistory]:
        return [item for item in self.bills.values() if not item.is_marked]

    @staticmethod
    def _sum(amounts: Iterable[Money | None], currency: str) -> int:
        return sum(item.minor for item in amounts if item and item.currency == currency)

    def owed(self, currency: str) -> int:
        """The bills to be paid, as far as their amounts are known."""
        return self._sum((item.owed for item in self.open_bills), currency)

    def marked(self, currency: str) -> int:
        """How much the owner says to have paid, which a balance may still include."""
        marked = (item for item in self.bills.values() if item.is_marked)
        return self._sum((item.explained for item in marked), currency)

    @property
    def has_raised_bill(self) -> bool:
        """Whether an open bill of unknown amount got another total since an amount was given."""
        return any(item.is_unknown and item.new_total is not None for item in self.open_bills)

    def unknown_totals(self, currency: str) -> int:
        """What the open bills of unknown amount add up to, as far as their totals are known."""
        unknown = (item for item in self.open_bills if item.is_unknown)
        return self._sum((named_total(item.reports) for item in unknown), currency)

    def may_lag(self, currency: str) -> bool:
        """Whether a balance in this currency may not have caught up with a raised bill."""
        if not self.balances or self.balances[-1][0].currency != currency:
            return False
        needed = self.owed(currency) + self.unknown_totals(currency)
        return self.has_raised_bill and self.balance(currency) < needed

    def may_be_incomplete(self) -> bool:
        """Whether there is any reason to doubt the total of the location."""
        unknown = [item for item in self.open_bills if item.is_unknown]
        if not unknown or not self.balances:
            return bool(unknown)
        money, given = self.balances[-1]
        if max(money.minor, 0) < self.owed(money.currency) or given != self.reported:
            return True
        totals = [named_total(item.reports) for item in unknown]
        foreign = any(total and total.currency != money.currency for total in totals)
        return foreign or self.may_lag(money.currency)

    def balance(self, currency: str) -> int:
        """The last balance given, if it was in this currency."""
        last = self.balances[-1][0] if self.balances else None
        return last.minor if last and last.currency == currency else 0

    def is_unexplained(self, currency: str) -> bool:
        """Whether the balance is more than the bills and the owner's marks account for."""
        return self.balance(currency) > self.owed(currency) + self.marked(currency)

    def is_settled(self, now: datetime) -> bool:
        """Whether it was said, not too long ago, that nothing is owed here."""
        if any(item.is_unknown or (item.owed and item.owed.minor) for item in self.open_bills):
            return False
        if any(self.is_unexplained(currency) for currency in CURRENCIES):
            return False
        if self.bills:
            return True
        if not self.balances:
            return False
        # A location that the provider dropped, without a debt, may be a cancelled contract.
        given = self.balances[-1][1]
        return given == self.reported or now - given <= LIMIT


class Provider:
    """Reports what the current step says."""

    manifest = Manifest("scripted", "Scripted", frozenset({"scripted.invalid"}), ())
    current: Check

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        raise AssertionError("there is a session")

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        raise AssertionError("nothing was asked")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        return session

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        if self.current.locations is None:
            raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")
        return Snapshot(self.current.locations, self.current.complete)


class World:
    """One database for all examples, each with an account of its own."""

    def __init__(self, repo: Repo) -> None:
        self.repo = repo
        self.now = START
        self.provider = Provider()
        registry = Registry(enable_simulated=False, providers=())
        registry._connectors["scripted"] = self.provider
        self.vault = Vault(repo, bytes(range(32)), lambda: self.now)
        self.runner = Runner(
            repo, self.vault, registry, lambda: self.now, Attempts(lambda: self.now)
        )
        self.household = repo.add_household("Home").id

    @contextmanager
    def account(self) -> Iterator[str]:
        self.now = START
        account_id = self.repo.add_account(self.household, "scripted", "Account").id
        self.vault.store(account_id, "session", {"token": "x"})
        try:
            yield account_id
        finally:
            self.repo.delete_account(account_id)

    def mark(self, location: str, name: str, paid: bool) -> None:
        places = {item.id: item.provider_location_id for item in self.repo.list_locations()}
        for item in self.repo.list_bills():
            if (places[item.location_id], item.provider_bill_id) == (location, name):
                self.repo.set_manual_paid(item.id, paid, self.now)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with tempfile.TemporaryDirectory() as folder:
        engine = open_database(Path(folder))
        try:
            yield World(Repo(engine))
        finally:
            engine.dispose()


def ron(minor: int) -> Money:
    return Money(minor, "RON")


# Without an amount twice as often, because that is what this is about.
TOTALS = [None, ron(100), ron(100), ron(150), Money(100, "EUR")]
LEFT = [None, None, ron(0), ron(60), ron(100), Money(60, "EUR")]
BALANCES = [None, None, ron(0), ron(100), ron(250), Money(100, "EUR")]


@cache
def facts(name: str) -> st.SearchStrategy[BillFacts]:
    return st.builds(
        BillFacts,
        st.just(name),
        st.none(),
        st.none(),
        st.sampled_from([None, date(2026, 12, 1), date(2026, 12, 30), date(2027, 6, 1)]),
        st.sampled_from(TOTALS),
        st.sampled_from(LEFT),
        st.booleans(),
    )


@cache
def places(name: str) -> st.SearchStrategy[LocationFacts]:
    reported = st.sets(st.sampled_from(BILLS)).flatmap(
        lambda names: st.tuples(*(facts(item) for item in sorted(names)))
    )
    balances = st.sampled_from(BALANCES)
    return st.builds(LocationFacts, st.just(name), st.just(name), reported, balances)


reports = st.sets(st.sampled_from(LOCATIONS)).flatmap(
    lambda names: st.tuples(*(places(name) for name in sorted(names)))
)
waits = st.sampled_from([timedelta(hours=1), timedelta(days=1), timedelta(days=3)])
checks = st.builds(Check, waits, reports, st.booleans())
agains = st.builds(
    Again,
    waits,
    st.booleans(),
    st.fixed_dictionaries(
        {"remaining": st.sampled_from([None, None, None, *LEFT])},
        optional={"total": st.sampled_from(TOTALS), "balance": st.sampled_from(BALANCES)},
    ),
    st.sampled_from([False, False, False, True]),
)
steps = st.one_of(
    checks,
    st.builds(Check, waits, st.none(), st.just(True)),
    agains,
    agains,
    st.builds(Mark, st.integers(0, 5), st.sampled_from([True, True, False])),
)


# The stories behind some mistakes, so that they are tried every time.
OWES = BillFacts("a", None, None, date(2026, 12, 30), ron(100), ron(100))
DAY = timedelta(days=1)


def first(*bills: BillFacts, balance: Money | None = None) -> Check:
    return Check(DAY, (LocationFacts("one", "one", bills, balance),), complete=True)


def again(**changes: Money | None) -> Again:
    return Again(DAY, True, changes, paid=False)


def total_of(view: LocationView, currency: str) -> int:
    amounts = view.amounts
    return amounts.due_now.get(currency, 0) + amounts.upcoming.get(currency, 0)


def assert_debts_are_told(known: LocationHistory, view: LocationView, account: AccountView) -> None:
    for currency in CURRENCIES:
        total, owed = total_of(view, currency), known.owed(currency)
        balance = known.balance(currency)
        # Bills count with the last amount given, and are never added to the balance.
        assert owed <= total <= max(owed, balance)
        # A balance above that counts, or there is a warning and the data is not complete.
        if known.is_unexplained(currency) and total < balance:
            assert view.amounts.mismatch
            assert account.completeness is Completeness.INCOMPLETE
        # A balance that has not reached the totals beside a raised bill may lag behind it.
        if known.may_lag(currency):
            assert view.amounts.incomplete
        # Without an unknown bill, a balance that the marks explain leaves the bills to count.
        if known.bills and not view.amounts.unknown_bills and not known.is_unexplained(currency):
            assert total == owed
    if view.amounts.incomplete:
        assert known.may_be_incomplete()
    # A warning about the balance needs a reason: the marks explain it up to their amounts.
    if view.amounts.mismatch:
        money = known.balances[-1][0]
        floor, owed = max(money.minor, 0), known.owed(money.currency)
        assert floor < owed or floor > owed + known.marked(money.currency)
    # A bill whose amount is not known is counted as such. An earlier balance does not cover it.
    unknown = sum(item.is_unknown for item in known.open_bills)
    assert view.amounts.unknown_bills == unknown
    if unknown and (not known.balances or known.balances[-1][1] != known.reported):
        assert account.completeness is Completeness.INCOMPLETE


def assert_ages_are_told(
    known: LocationHistory,
    view: LocationView,
    names: dict[str, str],
    account: AccountView,
    now: datetime,
) -> None:
    """An amount that the latest report left out comes with the time it was given."""
    counted = []
    for row in view.bills:
        history = known.bills[names[row.bill_id]]
        if row.remaining is None:
            assert row.remaining_from is None
            continue
        assert row.remaining == history.owed
        kept = history.reports[-1].remaining is None
        assert row.remaining_from == (history.given if kept else None)
        if kept and row.counted is not None:
            counted.append(history.given)
    given = known.balances[-1][1] if known.balances else None
    assert view.balance_from == (None if given == known.reported else given)
    if view.balance_from is not None and view.balance_counted is not None:
        counted.append(view.balance_from)
    if any(now - at > LIMIT for at in counted):
        assert account.completeness is not Completeness.COMPLETE


def assert_certainty(
    known: dict[str, LocationHistory],
    overview: Overview,
    last_success: datetime | None,
    now: datetime,
) -> None:
    """ "Nothing to pay" and "data complete" need a statement about every location."""
    if any(not place.bills and not place.balances for place in known.values()):
        assert overview.completeness is Completeness.INCOMPLETE
    text = due_text(overview.total, overview.completeness)
    # The page shows an amount instead if there is one.
    if text == "data.nothing_to_pay" and not overview.total.due_now:
        assert overview.completeness is Completeness.COMPLETE
        assert last_success is not None and now - last_success <= LIMIT
        assert known
        for place in known.values():
            assert not any(item.grew_silently for item in place.bills.values())
            upcoming = [item for item in place.open_bills if item.owed and item.owed.minor]
            assert upcoming == [] or overview.total.upcoming
            assert upcoming != [] or place.is_settled(now)


@settings(deadline=None, max_examples=300)
@example([first(OWES), Mark(0, True), again(total=ron(150), remaining=None)])
@example([first(OWES, replace(OWES, provider_bill_id="b", remaining=None), balance=ron(250))])
@example([first(OWES, balance=ron(100)), again(remaining=None, balance=None)])
@example([first(balance=ron(250)), first(replace(OWES, remaining=None))])
@example([first(OWES, balance=ron(100)), again(total=ron(150), remaining=None)])
@example([first(OWES), Mark(0, True), again(total=ron(150), remaining=ron(100))])
@example([first(replace(OWES, remaining=None), balance=ron(100)), Mark(0, True)])
# A kept amount, a marked bill of unknown amount and a new balance that the two explain.
@example(
    [
        first(OWES, replace(OWES, provider_bill_id="b", total=ron(150), remaining=None)),
        Mark(1, True),
        again(remaining=None, balance=ron(250)),
    ]
)
# A raised bill beside another one of unknown amount.
@example(
    [
        first(
            replace(OWES, remaining=None),
            replace(OWES, provider_bill_id="b", total=ron(150), remaining=None),
            balance=ron(250),
        ),
        Check(
            DAY,
            (
                LocationFacts(
                    "one",
                    "one",
                    (replace(OWES, total=ron(150), remaining=None),),
                    ron(250),
                ),
            ),
            complete=True,
        ),
    ]
)
# "Paid" is taken back after the total was raised.
@example(
    [
        first(OWES, balance=ron(100)),
        Again(DAY, True, {"total": ron(150), "remaining": None}, paid=True),
        again(remaining=None),
    ]
)
@given(sequence=st.lists(steps, min_size=4, max_size=10))
def test_a_reported_debt_is_never_lost(world: World, sequence: list[Step]) -> None:
    known: dict[str, LocationHistory] = {}
    last_success: datetime | None = None
    last = Check(timedelta(), (), complete=True)
    with world.account() as account_id:
        for step in sequence:
            if isinstance(step, Mark):
                bills = [
                    (name, bill) for name in sorted(known) for bill in sorted(known[name].bills)
                ]
                if bills:
                    name, bill = bills[step.which % len(bills)]
                    world.mark(name, bill, step.paid)
                    history = known[name].bills[bill]
                    history.marked_after = len(history.reports) if step.paid else None
            else:
                check = step.following(last) if isinstance(step, Again) else step
                last = check if check.locations else last
                world.now += check.after
                world.provider.current = check
                asyncio.run(world.runner.check(account_id))
                for report in check.locations or ():
                    place = known.setdefault(report.provider_location_id, LocationHistory())
                    place.hear(report, world.now)
                if check.locations and check.complete:
                    last_success = world.now
            overview = build_overview(world.repo, world.now)
            [account] = overview.households[0].accounts
            views = {view.label: view for view in account.locations}
            names = {item.id: item.provider_bill_id for item in world.repo.list_bills()}
            assert views.keys() == known.keys()
            for name, place in known.items():
                assert_debts_are_told(place, views[name], account)
                assert_ages_are_told(place, views[name], names, account, world.now)
            assert_certainty(known, overview, last_success, world.now)
