"""What the owner reads when a provider leaves something out, from the snapshot to the page."""

import re
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from website import Browser, Site, open_site, part, words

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
from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.storage.repo import RunOutcome

DAY = timedelta(days=1)
SOON = date(2026, 12, 30)
COMPLETE = pytest.mark.parametrize("complete", [True, False], ids=["complete", "partial"])
NOTHING = {"en": "Nothing to pay", "ro": "Nimic de plată"}


class Scripted:
    """Reports what a test gives it."""

    _FIELDS = (Field("username", "connector.simulated.username", secret=False),)
    manifest = Manifest("scripted", "Scripted", frozenset({"scripted.invalid"}), _FIELDS)

    def __init__(self) -> None:
        self.next: Snapshot | Exception = Snapshot((), complete=True)

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        raise AssertionError("there is a session")

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        raise AssertionError("nothing was asked")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        return session

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        if isinstance(self.next, Exception):
            raise self.next
        return self.next


class World:
    def __init__(self, site: Site) -> None:
        self.site = site
        self.provider = Scripted()
        site.services.registry._connectors["scripted"] = self.provider
        household = site.repo.add_household("Home")
        self.account = site.repo.add_account(household.id, "scripted", "Digi").id
        site.services.vault.store(self.account, "session", {"token": "x"})
        self.browser: Browser = site.browser()
        self.browser.sign_in()

    def check(self, *locations: LocationFacts, complete: bool = True) -> RunOutcome:
        self.provider.next = Snapshot(locations, complete)
        return self.run()

    def run(self) -> RunOutcome:
        return self.site.run(self.site.services.runner.check(self.account))

    def later(self, days: float = 1) -> None:
        """Time passes, and the browser signs in again if it has to."""
        self.site.now += days * DAY
        self.browser.sign_in()

    def page(self, path: str = "/", language: str = "en") -> httpx.Response:
        joint = "&" if "?" in path else "?"
        return self.browser.get(f"{path}{joint}lang={language}")

    def due(self, language: str = "en") -> str:
        """What the main tile says."""
        tile = re.search(r'(?s)<div class="main">(.*?)</div>', self.page(language=language).text)
        assert tile is not None
        return words(tile[1])

    def mark(self) -> None:
        [bill] = self.site.repo.list_bills()
        self.site.repo.set_manual_paid(bill.id, True, self.site.now)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    with open_site(tmp_path) as site:
        yield World(site)


def ron(minor: int) -> Money:
    return Money(minor, "RON")


def trust(complete: bool, otherwise: str = "Data complete") -> str:
    """What the badge says: a check that did not read everything leaves the data incomplete."""
    return otherwise if complete else "Data incomplete"


def bill(
    remaining: Money | None,
    name: str = "1",
    *,
    total: Money | None = None,
    due: date | None = SOON,
    paid: bool = False,
) -> BillFacts:
    return BillFacts(name, None, None, due, total or ron(10000), remaining, paid)


def place(*bills: BillFacts, balance: Money | None = None, name: str = "Main") -> LocationFacts:
    return LocationFacts(name, f"{name} Street", bills, balance)


# The balance


@COMPLETE
def test_a_balance_left_out_stays_due_and_says_how_old_it_is(world: World, complete: bool) -> None:
    world.check(place(balance=ron(25000)))
    assert world.due() == "Total due now 250.00 RON Data complete"
    assert "latest report" not in part(world.page(), "home-due")
    world.later()
    assert world.check(place(), complete=complete) is (
        RunOutcome.OK if complete else RunOutcome.PARTIAL
    )
    assert world.due() == f"Total due now 250.00 RON {trust(complete)}"
    line = part(world.page(), "home-due")
    assert "Not given in the latest report" in line and "23 Dec 2026, 10:00" in line
    assert "23 dec. 2026" in part(world.page(language="ro"), "home-due")


@COMPLETE
def test_a_balance_left_out_for_weeks_is_old_data(world: World, complete: bool) -> None:
    world.check(place(balance=ron(25000)))
    for _ in range(3):
        world.later(7)
        world.check(place(), complete=complete)
        assert world.due() == f"Total due now 250.00 RON {trust(complete, 'Old data')}"
    if complete:
        reason = part(world.page(), "reasons")
        assert "Main Street (Digi)" in reason and "23 Dec 2026, 10:00" in reason


def test_the_age_of_a_balance_counts_from_when_it_was_given(world: World) -> None:
    world.check(place(balance=ron(25000)))
    world.later(2)
    world.check(place())
    assert "Data complete" in world.due()
    world.site.now += timedelta(seconds=1)
    assert "Old data" in world.due()


@COMPLETE
def test_a_balance_of_zero_does_not_mean_nothing_to_pay_for_ever(
    world: World, complete: bool
) -> None:
    world.check(place(balance=ron(0)))
    assert world.due() == "Total due now Nothing to pay Data complete"
    world.later(3)
    world.check(place(), complete=complete)
    text = f"Nothing known to be due {trust(complete, 'Old data')}"
    assert world.due() == f"Total due now {text}"


@COMPLETE
def test_paid_bills_do_not_explain_away_a_balance(world: World, complete: bool) -> None:
    world.check(place(bill(ron(0)), balance=ron(25000)))
    assert world.due() == "Total due now Unknown Data incomplete"
    world.later()
    world.check(place(bill(ron(0))), complete=complete)
    assert world.due() == "Total due now Unknown Data incomplete"
    reason = "is higher than the known bills"
    assert f"for Main Street (Digi) {reason}" in part(world.page(), "reasons")
    assert "decât facturile cunoscute" in part(world.page(language="ro"), "reasons")
    warning = part(world.page(), "mismatch")
    assert "250.00 RON" in warning and "23 Dec 2026, 10:00" in warning


@pytest.mark.parametrize("balance", [0, -500])
def test_a_provider_that_says_zero_clears_the_balance(world: World, balance: int) -> None:
    world.check(place(balance=ron(25000)))
    world.later()
    world.check(place(balance=ron(balance)))
    assert world.due() == "Total due now Nothing to pay Data complete"


@COMPLETE
def test_nothing_ever_said_about_an_address_is_not_nothing_to_pay(
    world: World, complete: bool
) -> None:
    world.check(place(balance=ron(0), name="Other"))
    world.later()
    world.check(place(balance=ron(0), name="Other"), place(), complete=complete)
    for language, text in NOTHING.items():
        assert text not in world.due(language)
    assert "Data incomplete" in world.due()
    reason = part(world.page(), "reasons")
    assert "neither bills nor a balance" in reason and "Main Street (Digi)" in reason
    assert "Main Street (Digi)" in part(world.page(language="ro"), "reasons")
    # The first balance settles it.
    world.later()
    world.check(place(balance=ron(0), name="Other"), place(balance=ron(0)))
    assert world.due() == "Total due now Nothing to pay Data complete"


@COMPLETE
def test_a_balance_missing_beside_bills_that_agree_changes_nothing(
    world: World, complete: bool
) -> None:
    world.check(place(bill(ron(10000)), balance=ron(10000)))
    world.later(3)
    world.check(place(bill(ron(10000))), complete=complete)
    assert world.due() == f"Total due now 100.00 RON {trust(complete)}"
    assert 'id="mismatch"' not in world.page().text


def test_an_old_balance_and_new_bills_are_not_added_up(world: World) -> None:
    world.check(place(balance=ron(25000)))
    world.later(3)
    world.check(place(bill(ron(10000))))
    assert world.due() == "Total due now 100.00 RON Data incomplete"
    reasons = part(world.page(), "reasons")
    assert "higher than the known bills" in reasons and "last amount is from 23 Dec" in reasons
    warning = part(world.page(), "mismatch")
    assert "250.00 RON" in warning and "100.00 RON" in warning and "23 Dec 2026" in warning


def test_an_old_balance_does_not_vouch_for_a_new_bill_without_an_amount(world: World) -> None:
    world.check(place(balance=ron(25000)))
    world.later()
    world.check(place(bill(None)))
    assert world.due() == "Total due now 250.00 RON Data incomplete"


@pytest.mark.parametrize(("balance", "text"), [(30000, "300.00 RON"), (0, "Nothing to pay")])
def test_a_balance_that_comes_back_counts_again(world: World, balance: int, text: str) -> None:
    world.check(place(balance=ron(25000)))
    for _ in range(5):
        world.later()
        world.check(place())
    assert "Old data" in world.due()
    world.later()
    world.check(place(balance=ron(balance)))
    assert world.due() == f"Total due now {text} Data complete"
    assert "latest report" not in words(world.page())


# The bills


@COMPLETE
def test_the_owners_mark_survives_a_report_without_the_amount(world: World, complete: bool) -> None:
    world.check(place(bill(ron(10000))))
    world.mark()
    assert "Nothing to pay" in world.due()
    world.later()
    world.check(place(bill(None)), complete=complete)
    text = "Nothing to pay" if complete else "Nothing known to be due"
    assert world.due() == f"Total due now {text} {trust(complete)}"
    world.later()
    world.check(place(bill(ron(10000))))
    assert "Nothing to pay" in world.due()
    # Only another amount ends it.
    world.later()
    world.check(place(bill(ron(9000))))
    assert "90.00 RON" in world.due()


@COMPLETE
@pytest.mark.parametrize("marked", [True, False])
def test_a_bill_that_changed_without_saying_what_is_left_is_unknown(
    world: World, complete: bool, marked: bool
) -> None:
    world.check(place(bill(ron(10000))))
    if marked:
        world.mark()
    for _ in range(2):
        world.later()
        world.check(place(bill(None, total=ron(15000))), complete=complete)
        assert world.due() == "Total due now Unknown Data incomplete"
        assert "1 bill has an unknown amount" in part(world.page(), "reasons")
        assert "150.00 RON" in part(world.page(), "home-unknown")


@COMPLETE
def test_a_bill_without_its_amount_keeps_the_last_one(world: World, complete: bool) -> None:
    world.check(place(bill(ron(10000))))
    world.later()
    world.check(place(bill(None)), complete=complete)
    assert world.due() == f"Total due now 100.00 RON {trust(complete)}"
    for path, element in (("/", "home-due"), ("/bills", "bills")):
        line = part(world.page(path), element)
        assert "did not give the amount" in line and "23 Dec 2026, 10:00" in line
    world.later(2)
    world.check(place(bill(None)), complete=complete)
    assert world.due() == f"Total due now 100.00 RON {trust(complete, 'Old data')}"
    world.later()
    world.check(place(bill(ron(10000))))
    assert world.due() == "Total due now 100.00 RON Data complete"
    assert "did not give the amount" not in words(world.page())


@pytest.mark.parametrize("facts", [bill(ron(0)), bill(None, paid=True)], ids=["zero", "says paid"])
def test_a_provider_that_says_paid_settles_the_bill(world: World, facts: BillFacts) -> None:
    world.check(place(bill(ron(10000))))
    world.later()
    world.check(place(bill(None)))
    world.later()
    world.check(place(facts))
    assert world.due() == "Total due now Nothing to pay Data complete"


def test_a_paid_bill_that_grew_is_not_called_paid(world: World) -> None:
    world.check(place(bill(ron(0))))
    world.later()
    world.check(place(bill(None, total=ron(15000))))
    assert world.due() == "Total due now Unknown Data incomplete"


@pytest.mark.parametrize(
    ("balance", "text", "warned"),
    [
        # Agrees, so the bill keeps its date.
        (10000, "100.00 RON", False),
        # Newer than the amount of the bill, and more.
        (18000, "180.00 RON", False),
        # Never replaces a larger known debt.
        (6000, "100.00 RON", True),
    ],
)
def test_a_new_balance_beside_an_old_amount(
    world: World, balance: int, text: str, warned: bool
) -> None:
    world.check(place(bill(ron(10000))))
    world.later()
    world.check(place(bill(None), balance=ron(balance)))
    assert world.due() == f"Total due now {text} Data complete"
    assert ('id="mismatch"' in world.page().text) is warned


def test_an_overdue_bill_stays_overdue_without_its_date(world: World) -> None:
    world.check(place(bill(ron(10000), due=date(2026, 12, 1))))
    world.later()
    world.check(place(bill(ron(10000), due=None)))
    assert "1 Dec 2026" in part(world.page(), "home-overdue")


def test_an_address_that_was_never_explained_stays_unknown_when_it_vanishes(world: World) -> None:
    known = place(balance=ron(0), name="Other")
    world.check(known, place())
    for _ in range(3):
        world.later(3)
        world.check(known)
        assert world.due() == "Total due now Nothing known to be due Data incomplete"
        assert "neither bills nor a balance" in part(world.page(), "reasons")


# No address


@COMPLETE
def test_no_address_at_all_is_said_and_never_complete(world: World, complete: bool) -> None:
    for _ in range(2):
        assert world.check(complete=complete) is RunOutcome.PARTIAL
        assert world.due() == "Total due now Nothing known to be due Data incomplete"
        assert "No addresses were found for Digi" in part(world.page(), "reasons")
        assert "Nu s-a găsit nicio adresă pentru Digi" in part(world.page(language="ro"), "reasons")
        assert NOTHING["ro"] not in world.due("ro")
        assert "No addresses were found" in words(world.page("/health"))
        world.later()
    world.check(place(balance=ron(0)))
    assert world.due() == "Total due now Nothing to pay Data complete"


@COMPLETE
def test_addresses_that_all_vanish_keep_their_debt(world: World, complete: bool) -> None:
    world.check(place(balance=ron(25000)))
    world.later(3)
    assert world.check(complete=complete) is RunOutcome.PARTIAL
    assert world.due() == "Total due now 250.00 RON Data incomplete"


def test_a_failed_check_changes_nothing(world: World) -> None:
    world.check(place(balance=ron(25000)))
    world.later()
    world.provider.next = ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")
    assert world.run() is RunOutcome.FAILED
    assert world.due() == "Total due now 250.00 RON Data complete"
