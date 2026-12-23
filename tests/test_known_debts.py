"""Whatever happens during the checks, a debt the provider has reported is never lost.

Random sequences of checks go through the runner and the database. A small model remembers
what the provider said and the owner marked, and the overview is compared with it.
"""

import asyncio
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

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
from bill_collector.overview import Completeness, LocationView, Overview, build_overview
from bill_collector.runner import Runner
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import Vault
from bill_collector.web.present import due_text

START = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
LIMIT = timedelta(hours=48)
LOCATIONS = ("one", "two")
BILLS = ("a", "b", "c")


@dataclass(frozen=True)
class Check:
    """What one check reports, or ``None`` if it fails, and how long after the last one."""

    after: timedelta
    locations: tuple[LocationFacts, ...] | None
    complete: bool


@dataclass(frozen=True)
class Mark:
    """The owner says that a bill is paid, or takes that back."""

    location: str
    bill: str
    paid: bool


type Step = Check | Mark


@dataclass
class KnownBill:
    """What was said about a bill. ``owed`` is ``None`` while it is unknown."""

    total: int | None = None
    owed: int | None = None
    given: datetime = START
    marked: bool = False
    # Settled only because the provider called it paid, without an amount.
    called_paid: bool = False

    def hear(self, facts: BillFacts, now: datetime) -> None:
        total = None if facts.total is None else facts.total.minor
        if facts.remaining is not None:
            unchanged = self.owed == facts.remaining.minor and not self.called_paid
            self.marked = self.marked and unchanged
            self.owed, self.given, self.called_paid = facts.remaining.minor, now, False
        elif facts.explicitly_paid:
            self.owed, self.given, self.called_paid = 0, now, True
        elif self.called_paid or (self.owed == 0 and total not in (None, self.total)):
            self.owed, self.called_paid = None, False
        self.total = self.total if total is None else total


@dataclass
class KnownLocation:
    bills: dict[str, KnownBill] = field(default_factory=dict)
    balance: int | None = None
    given: datetime = START
    reported: datetime = START

    def hear(self, facts: LocationFacts, now: datetime) -> None:
        self.reported = now
        if facts.balance is not None:
            self.balance, self.given = facts.balance.minor, now
        for item in facts.bills:
            self.bills.setdefault(item.provider_bill_id, KnownBill()).hear(item, now)

    @property
    def open_bills(self) -> list[KnownBill]:
        return [item for item in self.bills.values() if not item.marked]

    @property
    def owed(self) -> int:
        """The bills to be paid, as far as their amounts are known."""
        return sum(item.owed or 0 for item in self.open_bills)

    @property
    def marked(self) -> int:
        """How much the owner says to have paid, which a balance may still include."""
        return sum(item.owed or 0 for item in self.bills.values() if item.marked)

    def is_settled(self, now: datetime) -> bool:
        """Whether it was said, not too long ago, that nothing is owed here."""
        if any(item.owed != 0 for item in self.open_bills):
            return False
        if (self.balance or 0) > self.marked:
            return False
        if self.bills:
            return True
        # A location that the provider dropped, without a debt, may be a cancelled contract.
        dropped = now - self.reported > LIMIT
        return dropped or (self.balance is not None and now - self.given <= LIMIT)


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
        registry = Registry(enable_simulated=False)
        registry._connectors["scripted"] = self.provider
        self.vault = Vault(repo, bytes(range(32)), lambda: self.now)
        self.runner = Runner(repo, self.vault, registry, lambda: self.now)
        self.household = repo.add_household("Home").id

    @contextmanager
    def account(self) -> Iterator[str]:
        self.now = START
        account_id = self.repo.add_account(self.household, "scripted", "Account", {}).id
        self.vault.store(account_id, "session", {"token": "x"})
        try:
            yield account_id
        finally:
            self.repo.delete_account(account_id)

    def mark(self, step: Mark) -> None:
        places = {item.id: item.provider_location_id for item in self.repo.list_locations()}
        for item in self.repo.list_bills():
            if (places[item.location_id], item.provider_bill_id) == (step.location, step.bill):
                self.repo.set_manual_paid(item.id, step.paid, self.now)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with tempfile.TemporaryDirectory() as folder:
        engine = open_database(Path(folder))
        try:
            yield World(Repo(engine))
        finally:
            engine.dispose()


def ron(minor: int | None) -> Money | None:
    return None if minor is None else Money(minor, "RON")


@cache
def facts(name: str) -> st.SearchStrategy[BillFacts]:
    return st.builds(
        BillFacts,
        st.just(name),
        st.none(),
        st.none(),
        st.sampled_from([None, date(2026, 12, 1), date(2026, 12, 30), date(2027, 6, 1)]),
        st.sampled_from([None, 100, 150]).map(ron),
        st.sampled_from([None, 0, 60, 100]).map(ron),
        st.booleans(),
    )


@cache
def places(name: str) -> st.SearchStrategy[LocationFacts]:
    reported = st.sets(st.sampled_from(BILLS)).flatmap(
        lambda names: st.tuples(*(facts(item) for item in sorted(names)))
    )
    balances = st.sampled_from([None, None, 0, 100, 250]).map(ron)
    return st.builds(LocationFacts, st.just(name), st.just(name), reported, balances)


reports = st.sets(st.sampled_from(LOCATIONS)).flatmap(
    lambda names: st.tuples(*(places(name) for name in sorted(names)))
)
waits = st.sampled_from([timedelta(hours=1), timedelta(days=1), timedelta(days=3)])
steps = st.one_of(
    st.builds(Check, waits, reports, st.booleans()),
    st.builds(Check, waits, st.none() | reports, st.just(True)),
    st.builds(Mark, st.sampled_from(LOCATIONS), st.sampled_from(BILLS), st.booleans()),
)


def total_of(view: LocationView) -> int:
    amounts = view.amounts
    return amounts.due_now.get("RON", 0) + amounts.upcoming.get("RON", 0)


def assert_no_debt_is_lost(known: KnownLocation, view: LocationView) -> None:
    total, amounts = total_of(view), view.amounts
    # Bills count with the last amount given.
    assert total >= known.owed
    # A balance above that counts as well, or there is a warning.
    if (known.balance or 0) > known.owed + known.marked:
        assert total >= (known.balance or 0) or amounts.mismatch
    # A bill whose amount is not known is counted as such.
    assert amounts.unknown_bills == sum(item.owed is None for item in known.open_bills)


def assert_old_amounts_are_old(known: KnownLocation, view: LocationView, now: datetime) -> None:
    counted = [item.given for item in known.open_bills if item.owed]
    if view.balance_counted is not None:
        counted = [known.given]
    if now - known.reported <= LIMIT and any(now - given > LIMIT for given in counted):
        listed = all(row.last_seen == known.reported for row in view.bills)
        assert view.old_since is not None or not listed


def assert_certainty(
    known: dict[str, KnownLocation],
    overview: Overview,
    last_success: datetime | None,
    now: datetime,
) -> None:
    """ "Nothing to pay" and "data complete" need a statement about every location."""
    text = due_text(overview.total, overview.completeness)
    # The page shows an amount instead if there is one.
    if text == "data.nothing_to_pay" and not overview.total.due_now:
        assert overview.completeness is Completeness.COMPLETE
        assert last_success is not None and now - last_success <= LIMIT
        assert known
        for place in known.values():
            upcoming = [item for item in place.open_bills if item.owed]
            assert upcoming == [] or overview.total.upcoming
            assert upcoming != [] or place.is_settled(now)


@settings(deadline=None, max_examples=200)
@given(sequence=st.lists(steps, min_size=1, max_size=8))
def test_a_reported_debt_is_never_lost(world: World, sequence: list[Step]) -> None:
    known: dict[str, KnownLocation] = {}
    last_success: datetime | None = None
    with world.account() as account_id:
        for step in sequence:
            if isinstance(step, Mark):
                world.mark(step)
                if (place := known.get(step.location)) and step.bill in place.bills:
                    place.bills[step.bill].marked = step.paid
            else:
                world.now += step.after
                world.provider.current = step
                asyncio.run(world.runner.check(account_id))
                for item in step.locations or ():
                    known.setdefault(item.provider_location_id, KnownLocation()).hear(
                        item, world.now
                    )
                if step.locations and step.complete:
                    last_success = world.now
            overview = build_overview(world.repo, world.now)
            [account] = overview.households[0].accounts
            views = {view.label: view for view in account.locations}
            assert views.keys() == known.keys()
            for name, place in known.items():
                assert_no_debt_is_lost(place, views[name])
                assert_old_amounts_are_old(place, views[name], world.now)
            assert_certainty(known, overview, last_success, world.now)
