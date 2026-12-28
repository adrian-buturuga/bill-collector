"""Whatever happens during the checks, a debt the provider has reported is never lost.

Random sequences of checks go through the runner and the database. The test keeps nothing but
the raw reports, the owner's marks and what the owner asked to stop counting. What is known is
worked out from all of them each time, without a state that is carried along as in the database,
and the overview is compared with it.
"""

import asyncio
import tempfile
from collections import Counter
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
    Field,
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
    Dismissal,
    LocationView,
    Overview,
    build_overview,
    dismissal_mark,
    stop_counting,
)
from bill_collector.runner import Runner
from bill_collector.storage.repo import Dismissed, Repo, open_database
from bill_collector.vault import Vault
from bill_collector.web.present import due_text, nothing_text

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
class Stop:
    """The owner asks to stop counting a known address or its balance, allowed or not."""

    which: int
    what: Dismissed


@dataclass(frozen=True)
class CountAgain:
    """The owner takes that back."""

    which: int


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


@dataclass(frozen=True)
class Drop:
    """A check that reads everything and no longer finds one of the addresses."""

    after: timedelta
    which: int

    def following(self, last: Check) -> Check:
        name, other = LOCATIONS[self.which], LOCATIONS[1 - self.which]
        kept = tuple(p for p in last.locations or () if p.provider_location_id != name)
        return Check(self.after, kept or (LocationFacts(other, other, ()),), complete=True)


@dataclass(frozen=True)
class Back:
    """The last answer with one address reported as given here."""

    after: timedelta
    place: LocationFacts
    complete: bool

    def following(self, last: Check) -> Check:
        name = self.place.provider_location_id
        others = tuple(p for p in last.locations or () if p.provider_location_id != name)
        return Check(self.after, (*others, self.place), self.complete)


@dataclass(frozen=True)
class Silent:
    """The last answer without any balance."""

    after: timedelta

    def following(self, last: Check) -> Check:
        places = tuple(replace(place, balance=None) for place in last.locations or ())
        return Check(self.after, places, complete=True)


@dataclass(frozen=True)
class Move:
    """The last answer with the bills of one address listed under the other one."""

    after: timedelta
    which: int
    complete: bool
    remaining: Money | None

    def following(self, last: Check) -> Check:
        source, target = LOCATIONS[self.which], LOCATIONS[1 - self.which]
        places = {place.provider_location_id: place for place in last.locations or ()}
        gone = places.get(source, LocationFacts(source, source, ()))
        there = places.get(target, LocationFacts(target, target, ()))
        moved = tuple(replace(item, remaining=self.remaining) for item in gone.bills)
        names = {item.provider_bill_id for item in moved}
        others = tuple(item for item in there.bills if item.provider_bill_id not in names)
        places[source] = replace(gone, bills=())
        places[target] = replace(there, bills=(*others, *moved))
        return Check(self.after, tuple(places.values()), self.complete)


type Step = Check | Again | Mark | Stop | CountAgain | Drop | Back | Silent | Move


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
    # Whether a check that read everything has left it out since it was last reported.
    missed: bool = False
    dismissed: Dismissed | None = None

    def may_stop(self, what: Dismissed) -> bool:
        """Only what the provider dropped: the address, or the balance of its last report."""
        if self.dismissed == "location":
            return False
        if what == "location":
            return self.missed
        kept = bool(self.balances) and self.balances[-1][1] != self.reported
        return self.dismissed is None and kept

    @property
    def as_counted(self) -> "LocationHistory":
        """What the totals go by: without the balance, if the owner dismissed that."""
        return replace(self, balances=[]) if self.dismissed == "balance" else self

    def hear(self, facts: LocationFacts, now: datetime) -> None:
        self.reported, self.missed = now, False
        # What is given again counts again: the address by any report, a balance by one.
        if facts.balance is not None or self.dismissed == "location":
            self.dismissed = None
        if facts.balance is not None:
            self.balances.append((facts.balance, now))
        for item in facts.bills:
            history = self.bills.setdefault(item.provider_bill_id, BillHistory())
            history.reports.append(item)
            history.times.append(now)

    @property
    def says_nothing_of_newer_amounts(self) -> bool:
        """Whether a balance of nothing is below what is owed and older than all of that."""
        if not self.balances or self.balances[-1][0].minor > 0:
            return False
        money = self.balances[-1][0]
        owing = (
            item
            for item in self.open_bills
            if item.owed and item.owed.minor and item.owed.currency == money.currency
        )
        newer = all(item.given > self.balances[-1][1] for item in owing)
        return newer and max(money.minor, 0) < self.owed(money.currency)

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
        # A balance covers neither a bill in another currency nor one without a total.
        uncovered = any(total is None or total.currency != money.currency for total in totals)
        return uncovered or self.may_lag(money.currency)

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
        # A location that the provider dropped, without a debt, may be a cancelled contract:
        # its last balance, of nothing or a credit, does not get old.
        given = self.balances[-1][1]
        return self.missed or given == self.reported or now - given <= LIMIT


class Provider:
    """Reports what the current step says."""

    _FIELDS = (Field("username", "connector.simulated.username", secret=False),)
    manifest = Manifest("scripted", "Scripted", frozenset({"scripted.invalid"}), _FIELDS)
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
            repo, self.vault, registry, lambda: self.now, Attempts(lambda: self.now, repo)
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

    def stop(self, location: str, what: Dismissed) -> Dismissal:
        """Ask as the page does, with what it would show."""
        [household] = build_overview(self.repo, self.now).households
        views = [view for account in household.accounts for view in account.locations]
        view = next(view for view in views if view.label == location)
        return stop_counting(self.repo, view.id, what, dismissal_mark(view, what), self.now)

    def count_again(self, location: str) -> None:
        for item in self.repo.list_locations():
            if item.provider_location_id == location:
                self.repo.set_dismissed(item.id, None)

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

# Stories in which addresses and balances come and go, and the owner dismisses them.
either = st.integers(0, 1)


def with_a_balance(name: str) -> st.SearchStrategy[LocationFacts]:
    given = st.sampled_from([item for item in BALANCES if item is not None])
    return st.builds(replace, places(name), balance=given)


both = st.tuples(*(with_a_balance(name) for name in LOCATIONS))
openings = st.builds(Check, waits, both, st.just(True))
stops = st.builds(Stop, either, st.sampled_from(["location", "balance"]))
comings_and_goings = st.one_of(
    stops,
    stops,
    stops,
    st.builds(Drop, waits, either),
    st.builds(Back, waits, st.sampled_from(LOCATIONS).flatmap(places), st.booleans()),
    st.builds(Silent, waits),
    st.builds(Silent, waits),
    st.builds(CountAgain, either),
    st.builds(Mark, st.integers(0, 5), st.just(True)),
    st.builds(Check, waits, st.none(), st.just(True)),
    agains,
)
dismissals = st.builds(
    lambda opening, rest: [opening, *rest],
    openings,
    st.lists(comings_and_goings, min_size=4, max_size=10),
)


# The stories behind some mistakes, so that they are tried every time.
OWES = BillFacts("a", None, None, date(2026, 12, 30), ron(100), ron(100))
DAY = timedelta(days=1)


def first(*bills: BillFacts, balance: Money | None = None) -> Check:
    return Check(DAY, (LocationFacts("one", "one", bills, balance),), complete=True)


def again(**changes: Money | None) -> Again:
    return Again(DAY, True, changes, paid=False)


def stated(history: BillHistory) -> datetime:
    """When the amount that a bill stands for was last stated."""
    return history.times[-1] if history.owed is None else history.given


def let_go(place: LocationHistory, history: BillHistory) -> None:
    """A balance stops standing for a bill that left, if it was given no earlier than that bill."""
    amount = history.explained if history.is_marked else history.owed
    if not place.balances or amount is None:
        return
    money, given = place.balances[-1]
    if given >= stated(history) and money.currency == amount.currency and money.minor > 0:
        place.balances[-1] = (Money(max(money.minor - amount.minor, 0), money.currency), given)


def move_bills(known: dict[str, LocationHistory], report: Sequence[LocationFacts]) -> None:
    """A provider with IDs of its own has one history per bill, where it was last named."""
    with_balance = {place.provider_location_id for place in report if place.balance is not None}
    for place in report:
        target = place.provider_location_id
        for item in place.bills:
            key = item.provider_bill_id
            for name in [name for name in known if name != target and key in known[name].bills]:
                history = known[name].bills.pop(key)
                if name not in with_balance:
                    let_go(known[name], history)
                known.setdefault(target, LocationHistory()).bills[key] = history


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
    # A balance below what is owed contradicts it, unless all of that was said since.
    if known.balances:
        money = known.balances[-1][0]
        if max(money.minor, 0) < known.owed(money.currency):
            assert view.amounts.mismatch != known.says_nothing_of_newer_amounts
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
    # Such a balance does not make anything old either.
    if known.says_nothing_of_newer_amounts:
        assert view.old_since == min((at for at in counted if now - at > LIMIT), default=None)
    if any(now - at > LIMIT for at in counted):
        assert account.completeness is not Completeness.COMPLETE


def assert_not_counted(view: LocationView, account: AccountView) -> None:
    """A dismissed address adds nothing and calls for nothing."""
    amounts = view.amounts
    assert not (amounts.due_now or amounts.upcoming or amounts.unknown_bills)
    assert not (amounts.incomplete or amounts.mismatch or view.stale or view.old_since)
    assert not (view.nothing_known or view.balance_unexplained or view.balance_counted)
    assert all(row.counted is None and row.not_counted for row in view.bills)


def assert_totals_add_up(views: Iterable[LocationView], overview: Overview) -> None:
    """Nothing but the dismissed addresses is left out of the whole."""
    counted = [view for view in views if view.dismissed != "location"]
    for currency in CURRENCIES:
        total = overview.total.due_now.get(currency, 0) + overview.total.upcoming.get(currency, 0)
        assert total == sum(total_of(view, currency) for view in counted)
    assert overview.unknown_bills == sum(view.amounts.unknown_bills for view in counted)


def assert_certainty(
    known: dict[str, LocationHistory],
    any_known: bool,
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
        assert any_known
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
# Nothing is owed as far as is known, but the last check did not read everything.
@example(
    [
        first(balance=ron(0)),
        Check(DAY, (LocationFacts("one", "one", (), ron(0)),), complete=False),
        Check(DAY, None, complete=True),
        first(balance=ron(0)),
    ]
)
@given(sequence=st.lists(steps, min_size=4, max_size=10))
def test_a_reported_debt_is_never_lost(world: World, sequence: list[Step]) -> None:
    play(world, sequence)


@settings(deadline=None, max_examples=200)
# A dropped address is dismissed, and then reported again without its balance.
@example(
    [
        first(OWES, balance=ron(100)),
        Check(DAY, (LocationFacts("two", "two", (), ron(0)),), complete=True),
        Stop(0, "location"),
        again(balance=None),
        first(OWES),
    ]
)
# A dropped balance is dismissed, stays so while it is left out, and counts once given.
@example(
    [
        first(OWES, replace(OWES, provider_bill_id="b", remaining=None), balance=ron(250)),
        again(balance=None),
        Stop(0, "balance"),
        again(balance=None),
        again(balance=ron(250)),
    ]
)
@given(sequence=dismissals)
def test_a_debt_leaves_the_totals_only_by_a_dismissal(world: World, sequence: list[Step]) -> None:
    play(world, sequence)


def once(places: tuple[LocationFacts, ...], backwards: bool) -> tuple[LocationFacts, ...]:
    """The same report with every bill at one address only."""
    named: set[str] = set()
    result = []
    for place in reversed(places) if backwards else places:
        bills = tuple(item for item in place.bills if item.provider_bill_id not in named)
        named.update(item.provider_bill_id for item in bills)
        result.append(replace(place, bills=bills))
    return tuple(result)


moves = st.builds(Move, waits, either, st.booleans(), st.sampled_from(LEFT))
movements = st.one_of(
    st.builds(Check, waits, st.builds(once, reports, st.booleans()), st.booleans()),
    moves,
    moves,
    moves,
    agains,
    st.builds(Mark, st.integers(0, 5), st.sampled_from([True, True, False])),
    st.builds(Silent, waits),
    st.builds(Drop, waits, either),
    stops,
)


@settings(deadline=None, max_examples=300)
# Marked, then named at the other address without what is left of it.
@example([first(OWES), Mark(0, True), Move(DAY, 0, True, None)])
# An address that owed nothing gets a bill, and says nothing of its balance any more.
@example([first(balance=ron(0)), first(OWES), again(), Again(timedelta(days=3), True, {}, False)])
# The bill takes its part of the old balance along.
@example([first(OWES, balance=ron(100)), Move(DAY, 0, True, ron(100))])
@given(sequence=st.lists(movements, min_size=3, max_size=10))
def test_a_bill_that_moves_is_counted_once(world: World, sequence: list[Step]) -> None:
    play(world, sequence, unique=True)


# A provider that tells the truth: every bill has one amount and one address, a balance is what
# the address's bills add up to, and each report names every bill.
AMOUNTS = {"a": 100, "b": 60, "c": 35}


@dataclass(frozen=True)
class Telling:
    """One report: where each bill is, and which addresses are reported, with a balance or not."""

    after: timedelta
    where: dict[str, str]
    silent: frozenset[str]
    absent: frozenset[str]


tellings = st.builds(
    Telling,
    waits,
    st.dictionaries(st.sampled_from(BILLS), st.sampled_from(LOCATIONS)),
    st.sets(st.sampled_from(LOCATIONS)).map(frozenset),
    st.sets(st.sampled_from(LOCATIONS)).map(frozenset),
)
truths = st.one_of(tellings, st.builds(Mark, st.integers(0, 5), st.booleans()))


class Truth:
    """What there is to pay, and which bills each address's last balance still includes."""

    def __init__(self) -> None:
        self.where: dict[str, str] = {}
        self.said: dict[str, datetime] = {}
        self.covered: dict[str, tuple[set[str], datetime]] = {}
        self.marked: set[str] = set()

    def report(self, telling: Telling, now: datetime) -> tuple[LocationFacts, ...]:
        where = self.where | telling.where
        places = []
        for name in LOCATIONS:
            here = [key for key in sorted(where) if where[key] == name]
            if name in telling.absent and not here:
                self._leave(name, where)
                continue
            balance = None
            if name in telling.silent:
                self._leave(name, where)
            else:
                balance = ron(sum(AMOUNTS[key] for key in here))
                self.covered[name] = (set(here), now)
            bills = tuple(
                replace(OWES, provider_bill_id=k, remaining=ron(AMOUNTS[k])) for k in here
            )
            places.append(LocationFacts(name, name, bills, balance))
        self.where = where
        self.said = dict.fromkeys(where, now)
        return tuple(places)

    def _leave(self, name: str, where: dict[str, str]) -> None:
        """A balance that is not given again lets go of the bills that left, unless it is older."""
        bills, given = self.covered.get(name, (set(), START))
        gone = {key for key in bills if where[key] != name and self.said[key] <= given}
        bills -= gone

    def total(self) -> int:
        result = 0
        for name in LOCATIONS:
            here = {key for key, at in self.where.items() if at == name}
            # The bills count, unless marked; a balance stands in only if there are none.
            unpaid = here - self.marked if here else self.covered.get(name, (set(), START))[0]
            result += sum(AMOUNTS[key] for key in unpaid)
        return result


@settings(deadline=None, max_examples=300)
# A balance, then the address is gone and the bill is named at the other one.
@example(
    [
        Telling(DAY, {"a": "one"}, frozenset(), frozenset()),
        Telling(DAY, {"a": "two"}, frozenset(), frozenset({"one"})),
    ]
)
# The bill has been stated again since the balance: that one stays, which shows too much.
@example(
    [
        Telling(DAY, {"a": "one"}, frozenset(), frozenset()),
        Telling(DAY, {}, frozenset({"one"}), frozenset()),
        Telling(DAY, {"a": "two"}, frozenset({"one"}), frozenset()),
    ]
)
@given(sequence=st.lists(truths, min_size=2, max_size=10))
def test_a_bill_is_one_amount_whatever_its_address(
    world: World, sequence: list[Telling | Mark]
) -> None:
    truth = Truth()
    world.provider.manifest = replace(Provider.manifest, unique_bill_ids=True)
    with world.account() as account_id:
        for step in sequence:
            if isinstance(step, Mark):
                mark_truly(world, truth, step)
            else:
                world.now += step.after
                world.provider.current = Check(step.after, truth.report(step, world.now), True)
                asyncio.run(world.runner.check(account_id))
            total = build_overview(world.repo, world.now).total
            amounts = Counter(total.due_now) + Counter(total.upcoming)
            assert amounts.get("RON", 0) == truth.total()


def mark_truly(world: World, truth: Truth, step: Mark) -> None:
    if truth.where:
        key = sorted(truth.where)[step.which % len(truth.where)]
        world.mark(truth.where[key], key, step.paid)
        (truth.marked.add if step.paid else truth.marked.discard)(key)


def decide(world: World, known: dict[str, LocationHistory], step: Stop | CountAgain) -> None:
    """Let the owner stop counting something, or count it again."""
    if not known:
        return
    name = sorted(known)[step.which % len(known)]
    if isinstance(step, CountAgain):
        world.count_again(name)
        known[name].dismissed = None
        return
    # Asking once more for what is dismissed already is answered like the first time.
    allowed = known[name].may_stop(step.what) or known[name].dismissed == step.what
    assert (world.stop(name, step.what) is Dismissal.DONE) == allowed
    if allowed:
        known[name].dismissed = step.what


def mark_one(world: World, known: dict[str, LocationHistory], step: Mark) -> None:
    """Let the owner mark one of the known bills, or take that back."""
    bills = [(name, bill) for name in sorted(known) for bill in sorted(known[name].bills)]
    if bills:
        name, bill = bills[step.which % len(bills)]
        world.mark(name, bill, step.paid)
        history = known[name].bills[bill]
        history.marked_after = len(history.reports) if step.paid else None


def assert_missing_is_told(short: bool, account: AccountView, overview: Overview) -> None:
    """After a check that did not read everything, nothing is called complete or nothing."""
    assert account.partial == short
    if not short:
        return
    [household] = overview.households
    for part in (account, household):
        assert part.completeness is Completeness.INCOMPLETE
    assert overview.completeness is Completeness.INCOMPLETE
    assert due_text(overview.total, overview.completeness) != "data.nothing_to_pay"
    assert nothing_text(overview.total, overview.completeness) == "data.unknown"


@dataclass(frozen=True)
class Checks:
    """What the checks so far amount to."""

    last_success: datetime | None = None
    # The last check that got an answer did not read everything.
    short: bool = False

    def after(self, check: Check, now: datetime) -> "Checks":
        """One that fails says nothing either way."""
        if check.locations is None:
            return self
        if check.locations and check.complete:
            return Checks(now)
        return Checks(self.last_success, short=True)


def assert_shown(world: World, known: dict[str, LocationHistory], checks: Checks) -> None:
    """Compare the overview with what is known."""
    overview = build_overview(world.repo, world.now)
    [account] = overview.households[0].accounts
    views = {view.label: view for view in account.locations}
    names = {item.id: item.provider_bill_id for item in world.repo.list_bills()}
    assert views.keys() == known.keys()
    counted = {}
    for name, place in known.items():
        view = views[name]
        assert (view.vanished, view.dismissed) == (place.missed, place.dismissed)
        assert_ages_are_told(place, view, names, account, world.now)
        if place.dismissed == "location":
            assert_not_counted(view, account)
        else:
            counted[name] = place.as_counted
            assert_debts_are_told(counted[name], view, account)
    assert_totals_add_up(views.values(), overview)
    assert_certainty(counted, bool(known), overview, checks.last_success, world.now)
    assert_missing_is_told(checks.short, account, overview)


def play(world: World, sequence: list[Step], *, unique: bool = False) -> None:
    """Go through the steps and compare the overview with the model after each.

    ``unique`` says that the provider's bill IDs are its own, whatever the address.
    """
    world.provider.manifest = replace(Provider.manifest, unique_bill_ids=unique)
    known: dict[str, LocationHistory] = {}
    checks = Checks()
    last = Check(timedelta(), (), complete=True)
    with world.account() as account_id:
        for step in sequence:
            if isinstance(step, Stop | CountAgain):
                decide(world, known, step)
            elif isinstance(step, Mark):
                mark_one(world, known, step)
            else:
                check = step if isinstance(step, Check) else step.following(last)
                last = check if check.locations else last
                world.now += check.after
                world.provider.current = check
                asyncio.run(world.runner.check(account_id))
                if unique:
                    move_bills(known, check.locations or ())
                for report in check.locations or ():
                    place = known.setdefault(report.provider_location_id, LocationHistory())
                    place.hear(report, world.now)
                checks = checks.after(check, world.now)
                if check.locations and check.complete:
                    given = {report.provider_location_id for report in check.locations}
                    for name in known.keys() - given:
                        known[name].missed = True
            assert_shown(world, known, checks)
