import asyncio
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import escape, unescape
from pathlib import Path

import httpx
import pytest
from fastapi.routing import iter_route_contexts
from website import LOCAL, NOW, RIGHT, Browser, Site, csrf_in, open_site, part, words

from prepare import not_simulated

from bill_collector.connectors.base import (
    Challenge,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Manifest,
    Reply,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.simulated import SimulatedConnector
from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.runner import PAUSED
from bill_collector.storage.repo import AccountState, RunOutcome
from bill_collector.web.rendering import clean

HOSTILE = "<script>alert(1)</script>\"'><img src=x onerror=alert(2)>"
HX = {"HX-Request": "true"}
TODAY = date(2026, 12, 23)


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


@pytest.fixture
def browser(site: Site) -> Browser:
    browser = site.browser()
    browser.sign_in()
    return browser


def ron(minor: int) -> Money:
    return Money(minor, "RON")


def bill(
    name: str,
    due: date | None,
    remaining: Money | None,
    *,
    total: Money | None = None,
    paid: bool = False,
) -> BillFacts:
    return BillFacts(name, f"N-{name}", None, due, total or remaining, remaining, paid)


def place(name: str, *bills: BillFacts, balance: Money | None = None) -> LocationFacts:
    return LocationFacts(name, f"{name} Street", bills, balance)


OVERDUE = bill("late", date(2026, 12, 15), ron(8900))
THIS_MONTH = bill("now", date(2026, 12, 28), ron(123456))
NO_DATE = bill("undated", None, ron(700))
UPCOMING = bill("later", date(2027, 1, 14), ron(4200))
UNKNOWN = bill("unclear", date(2026, 12, 30), None, total=ron(5000))
PAID = bill("done", date(2026, 12, 1), ron(0), total=ron(3300), paid=True)


class Home:
    """What the tests put into the database."""

    def __init__(self, site: Site) -> None:
        self.site = site
        self.repo = site.repo

    def household(self, name: str = "Home") -> str:
        return self.repo.add_household(name).id

    def account(
        self,
        household: str,
        label: str,
        *locations: LocationFacts,
        checked: datetime | None = NOW,
        state: AccountState = AccountState.OK,
        connector: str = "simulated",
    ) -> str:
        account_id = self.repo.add_account(household, connector, label).id
        if checked is not None:
            self.check(account_id, checked, *locations)
        self.repo.set_state(account_id, state)
        return account_id

    def check(
        self,
        account_id: str,
        at: datetime,
        *locations: LocationFacts,
        outcome: RunOutcome = RunOutcome.OK,
        category: ErrorCategory | None = None,
    ) -> None:
        self.repo.save_locations(account_id, locations, at)
        run = self.repo.start_run(account_id, at)
        self.repo.finish_run(run, outcome, category, 0, at)

    def location(self, account_id: str, name: str) -> str:
        found = self.repo.list_locations(account_id)
        return next(item.id for item in found if item.provider_location_id == name)

    def bill(self, name: str) -> str:
        return next(item.id for item in self.repo.list_bills() if item.provider_bill_id == name)


@pytest.fixture
def home(site: Site) -> Home:
    return Home(site)


# Overview: what is shown


def test_bills_are_shown_in_four_groups(home: Home, browser: Browser) -> None:
    flat = home.household()
    everything = (OVERDUE, THIS_MONTH, NO_DATE, UPCOMING, UNKNOWN, PAID)
    home.account(flat, "Digi", place("Main", *everything))
    page = browser.get("/")
    overdue = part(page, "home-overdue")
    due = part(page, "home-due")
    assert "Overdue" in overdue and "89.00 RON" in overdue and "15 Dec 2026" in overdue
    assert "1,234.56 RON" in due and "7.00 RON" in due and "no due date" in due.lower()
    assert "42.00 RON" in part(page, "home-upcoming")
    unknown = part(page, "home-unknown")
    assert "amount unknown" in unknown.lower() and "0.00" not in unknown.replace("50.00", "")
    # Paid bills are on the bills page.
    assert "33.00" not in words(page)
    totals = part(page, "totals")
    assert "To pay in December 1,234.56 RON" in totals
    assert "Outstanding 96.00 RON" in totals and "1 overdue bill" in totals
    assert "Total due now 1,330.56 RON" in totals
    assert "Upcoming 42.00 RON" in totals


def test_romanian_amounts_dates_and_plurals(home: Home, browser: Browser) -> None:
    flat = home.household("Părinți")
    late = [bill(f"late{n}", date(2026, 12, 15), ron(100)) for n in range(20)]
    home.account(flat, "Digi", place("Main", THIS_MONTH, *late))
    page = browser.get("/?lang=ro")
    totals = part(page, "totals")
    assert "De plătit în decembrie 1.234,56 RON" in totals
    assert "20 de facturi restante" in totals
    assert "28 dec. 2026" in part(page, "parinti-due")
    assert "Părinți" in words(page)


def test_an_unknown_amount_is_never_zero(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", bill("x", TODAY, None)))
    for language in ("en", "ro"):
        page = browser.get(f"/?lang={language}")
        text = part(page, "live")
        assert not re.search(r"\b0[.,]00\b", text)
        unknown = "unknown" if language == "en" else "necunoscut"
        assert unknown in part(page, "totals").lower()
        assert unknown in part(page, "home-unknown").lower()


def test_a_balance_that_stands_in_for_bills_is_a_line_of_its_own(
    home: Home, browser: Browser
) -> None:
    facts = place("Main", OVERDUE, UNKNOWN, balance=ron(15000))
    home.account(home.household(), "Engie", facts)
    page = browser.get("/")
    due = part(page, "home-due")
    assert "From the provider's balance" in due and "150.00 RON" in due
    # The overdue bill is part of that balance, so the lines still explain the total.
    assert "included in the balance" in part(page, "home-overdue")
    assert "Outstanding 150.00 RON" in part(page, "totals")


def test_a_later_bill_that_is_part_of_a_balance_stays_with_later_ones(
    home: Home, browser: Browser
) -> None:
    facts = place("Main", UPCOMING, THIS_MONTH, UNKNOWN, balance=ron(200000))
    home.account(home.household(), "Engie", facts)
    page = browser.get("/")
    for group, amount in (("upcoming", "42.00 RON"), ("due", "1,234.56 RON")):
        text = part(page, f"home-{group}")
        assert amount in text and "included in the balance" in text
    assert "Total due now 2,000.00 RON" in part(page, "totals")


def test_a_disagreeing_balance_is_a_warning_of_its_own(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Engie", place("Main", THIS_MONTH, balance=ron(500)))
    page = browser.get("/")
    warning = part(page, "mismatch")
    assert "Main Street" in warning and "5.00 RON" in warning and "1,234.56 RON" in warning
    assert "complete" in part(page, "totals").lower()


def test_a_balance_nobody_explains_is_not_shown_as_nothing_to_pay(
    home: Home, browser: Browser
) -> None:
    home.account(home.household(), "Engie", place("Main", PAID, balance=ron(9900)))
    page = browser.get("/")
    assert "nothing" not in part(page, "totals").lower()
    assert "99.00 RON" in part(page, "mismatch")


def test_only_what_disagrees_is_listed(home: Home, browser: Browser) -> None:
    flat = home.household()
    home.account(flat, "Engie", place("Main", THIS_MONTH, balance=ron(500)))
    for language, later in (("en", "due later"), ("ro", "scadente mai târziu")):
        assert later not in part(browser.get(f"/?lang={language}"), "mismatch")
    home.account(flat, "Digi", place("Other", THIS_MONTH, UPCOMING, balance=ron(500)))
    assert "scadente mai târziu 42,00 RON" in part(browser.get("/?lang=ro"), "mismatch")


def test_several_currencies_of_a_household_are_kept_apart(home: Home, browser: Browser) -> None:
    euro = bill("euro", date(2026, 12, 29), Money(1200, "EUR"))
    home.account(home.household(), "Digi", place("Main", NO_DATE, euro))
    home.account(home.household("Cabin"), "Orange", place("Other", PAID))
    page = browser.get("/")
    assert "Total due now 12.00 EUR · 7.00 RON" in part(page, "household-home")
    assert re.search(r'\s<span class="between">·</span>\s', page.text)


def test_upcoming_has_one_name(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", UPCOMING))
    for language, name in (("en", "Upcoming"), ("ro", "Urmează")):
        page = browser.get(f"/?lang={language}")
        assert f"{name} 42" in part(page, "totals")
        assert part(page, "home-upcoming").startswith(name)


def test_currencies_are_never_added(home: Home, browser: Browser) -> None:
    euro = bill("euro", date(2026, 12, 29), Money(1000, "EUR"))
    home.account(home.household(), "Digi", place("Main", THIS_MONTH, euro))
    totals = part(browser.get("/"), "totals")
    assert "10.00 EUR" in totals and "1,234.56 RON" in totals


# Overview: how far it can be trusted


def test_complete_data_is_said_to_be_complete(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", PAID))
    page = browser.get("/")
    assert "Data complete" in part(page, "totals")
    assert "Nothing to pay" in part(page, "totals")
    assert 'id="reasons"' not in page.text


@pytest.mark.parametrize("why", ["stale", "incomplete"])
def test_nothing_known_is_not_nothing_to_pay(home: Home, browser: Browser, why: str) -> None:
    flat, cabin = home.household(), home.household("Cabin")
    checked = NOW - timedelta(days=3) if why == "stale" else NOW
    home.account(flat, "Digi", place("Main", PAID), checked=checked)
    home.account(cabin, "Fine", place("Other", PAID))
    if why == "incomplete":
        home.account(flat, "Never", checked=None)
    page = browser.get("/")
    totals = part(page, "totals")
    assert "Nothing to pay" not in totals and "None" not in totals.replace("None known", "")
    assert "Total due now Nothing known to be due" in totals
    assert ("Digi" if why == "stale" else "Never") in part(page, "reasons")
    subtotal = words(part_html(page, "household-home").split("</p>")[0])
    assert "Nothing known to be due" in subtotal
    assert "None known" in totals if why == "stale" else "Unknown" in totals
    romanian = part(browser.get("/?lang=ro"), "totals")
    assert "Nimic de plată" not in romanian and "Nu se cunoaște nimic de plată" in romanian


def due_now(page: httpx.Response, household: str = "home") -> tuple[str, str]:
    """What the main tile and the household's line say, each with its label."""
    tile = re.search(r'(?s)<div class="main">(.*?)</div>', page.text)
    line = re.search(
        r'(?s)<p class="subtotal">(.*?)</p>', part_html(page, f"household-{household}")
    )
    assert tile is not None and line is not None
    return words(tile[1]), words(line[1])


@pytest.mark.parametrize("age", [0, 3])
def test_a_due_bill_without_an_amount_is_not_nothing(
    home: Home, browser: Browser, age: int
) -> None:
    then = NOW - timedelta(days=age)
    home.account(home.household(), "Digi", place("Main", UNKNOWN), checked=then)
    home.account(home.household("Cabin"), "Fine", place("Other", PAID))
    expected = {
        "en": "Total due now Unknown Data incomplete",
        "ro": "Total de plată acum Necunoscut Date incomplete",
    }
    for language, text in expected.items():
        assert due_now(browser.get(f"/?lang={language}")) == (text, text)


def test_a_known_amount_is_shown_beside_unknown_bills(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", UNKNOWN, OVERDUE))
    home.account(home.household("Cabin"), "Fine", place("Other", PAID))
    expected = {
        "en": "Total due now 89.00 RON Data incomplete",
        "ro": "Total de plată acum 89,00 RON Date incomplete",
    }
    for language, text in expected.items():
        assert due_now(browser.get(f"/?lang={language}")) == (text, text)


@pytest.mark.parametrize("why", ["stale", "never"])
def test_missing_data_without_unknown_bills_is_nothing_known(
    home: Home, browser: Browser, why: str
) -> None:
    then = NOW - timedelta(days=3) if why == "stale" else None
    facts = () if then is None else (place("Main", PAID),)
    home.account(home.household(), "Digi", *facts, checked=then)
    home.account(home.household("Cabin"), "Fine", place("Other", PAID))
    badges = {"stale": ("Old data", "Date vechi"), "never": ("Data incomplete", "Date incomplete")}
    english, romanian = badges[why]
    text = f"Total due now Nothing known to be due {english}"
    assert due_now(browser.get("/?lang=en")) == (text, text)
    text = f"Total de plată acum Nu se cunoaște nimic de plată {romanian}"
    assert due_now(browser.get("/?lang=ro")) == (text, text)
    assert due_now(browser.get("/?lang=en"), "cabin")[1] == (
        "Total due now Nothing to pay Data complete"
    )


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
@pytest.mark.parametrize("state", list(AccountState))
def test_a_refusal_is_not_a_fresh_check(
    site: Site, home: Home, browser: Browser, category: ErrorCategory, state: AccountState
) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE), state=state)
    site.wait(hours=1)
    run = site.repo.start_run(account, site.now)
    site.repo.finish_run(run, RunOutcome.FAILED, category, 0, site.now)
    page = browser.get("/")
    assert "Data complete" in part(page, "totals")
    text = part(page, "live")
    assert "Last successful check: 23 Dec 2026, 10:00" in text and "11:00" not in text
    found = part(page, "reasons")
    assert "The provider refused a recent request for Digi" in found
    if state in PAUSED:
        assert "paused until you sign in" in found
    else:
        assert "Automatic checks are paused until 24 Dec 2026, 0" in found
    assert "had problems" not in found
    assert "refused a recent request for Digi" in part(browser.get("/bills"), "reasons")
    romanian = part(browser.get("/?lang=ro"), "live")
    assert "Furnizorul a refuzat o cerere recentă pentru Digi" in romanian
    assert "Ultima verificare reușită: 23 dec. 2026, 10:00" in romanian
    # Until a check gets an answer again.
    site.wait(hours=7)
    home.check(account, site.now, place("Main", OVERDUE))
    assert "refused" not in part(browser.get("/?lang=en"), "live")


def test_a_pause_that_is_over_is_not_announced(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    run = site.repo.start_run(account, NOW)
    site.repo.finish_run(run, RunOutcome.FAILED, ErrorCategory.BLOCKED, 0, NOW)
    # The check of the next day is due and has not started yet.
    site.wait(days=1, hours=1)
    assert site.services.scheduler.next_check(account) == site.now
    browser.sign_in()
    english = part(browser.get("/?lang=en"), "reasons")
    assert "The provider refused a recent request for Digi." in english
    assert "paused" not in english
    romanian = part(browser.get("/?lang=ro"), "reasons")
    assert "Furnizorul a refuzat o cerere recentă pentru Digi." in romanian
    assert "oprite" not in romanian


def test_a_refusal_before_the_first_data_is_told(home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", checked=None, state=AccountState.NEW)
    run = home.repo.start_run(account, NOW)
    home.repo.finish_run(run, RunOutcome.FAILED, ErrorCategory.BLOCKED, 0, NOW)
    page = browser.get("/")
    assert "refused a recent request for Digi" in part(page, "reasons")
    assert "Last successful check" not in part(page, "live")


def test_an_account_that_never_succeeded_is_named(home: Home, browser: Browser) -> None:
    flat = home.household()
    home.account(flat, "Digi", place("Main", OVERDUE))
    home.account(flat, "New one", checked=None, state=AccountState.ACTION_REQUIRED)
    page = browser.get("/")
    assert "Data incomplete" in part(page, "totals")
    reasons = part(page, "reasons")
    assert "New one" in reasons and "never" in reasons and "Digi" not in reasons


def test_an_old_account_is_named_with_its_age(home: Home, browser: Browser) -> None:
    then = NOW - timedelta(days=3)
    home.account(
        home.household(),
        "Digi",
        place("Main", OVERDUE),
        checked=then,
        state=AccountState.ACTION_REQUIRED,
    )
    page = browser.get("/")
    assert "Old data" in part(page, "totals") and "89.00 RON" in part(page, "totals")
    reasons = part(page, "reasons")
    assert "Digi" in reasons and "20 Dec 2026, 10:00" in reasons


def test_an_address_the_provider_dropped_is_named(home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", checked=None)
    home.check(account, NOW - timedelta(days=5), place("Old", OVERDUE), place("Main", PAID))
    home.check(account, NOW, place("Main", PAID))
    page = browser.get("/")
    assert "Old data" in part(page, "totals")
    reasons = part(page, "reasons")
    assert "Old Street" in reasons and "18 Dec 2026" in reasons and "Main Street" not in reasons


def test_unknown_bills_are_counted(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", UNKNOWN))
    page = browser.get("/")
    assert "Data incomplete" in part(page, "totals")
    assert "1 bill has an unknown amount" in part(page, "reasons")


def test_problems_are_told_even_if_the_data_is_complete(home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    failed = RunOutcome.FAILED
    home.check(account, NOW, outcome=failed, category=ErrorCategory.PROVIDER_UNAVAILABLE)
    home.repo.set_state(account, AccountState.FAILING)
    page = browser.get("/")
    assert "Data complete" in part(page, "totals")
    reasons = part(page, "reasons")
    assert "last check had problems" in reasons and "Digi" in reasons


@pytest.mark.parametrize("state", [AccountState.ACTION_REQUIRED, AccountState.INVALID_CREDENTIALS])
@pytest.mark.parametrize("checked", [NOW, None])
def test_an_account_that_waits_for_its_owner_says_so(
    home: Home, browser: Browser, state: AccountState, checked: datetime | None
) -> None:
    account = home.account(
        home.household(), "PPC", place("Main", OVERDUE), checked=checked, state=state
    )
    for language, said in (
        ("en", "PPC is not checked until you sign in."),
        ("ro", "PPC nu este verificat până nu vă conectați."),
    ):
        reasons = part_html(browser.get(f"/?lang={language}"), "reasons").partition("</ul>")[0]
        [line] = [item for item in reasons.split("<li>") if said in unescape(item)]
        assert f'href="/accounts/{account}/signin"' in line
        # One reason about it, not a second about problems.
        assert "had problems" not in reasons and "a avut probleme" not in reasons


def test_an_account_signed_in_again_is_not_called_faulty(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", OVERDUE), state=AccountState.NEW)
    text = part(browser.get("/"), "reasons")
    assert "Not checked yet since the last sign-in: Digi" in text and "problems" not in text


def test_a_bill_that_is_no_longer_listed_must_be_checked(home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE), checked=None)
    home.check(account, NOW - timedelta(days=1), place("Main", OVERDUE))
    home.check(account, NOW, place("Main"))
    text = part(browser.get("/"), "home-overdue")
    assert "Not in the provider's latest report, please check" in text
    assert "89.00 RON" in text
    assert "was paid" not in text and "been paid" not in text


def test_every_warning_state_has_a_reason(home: Home, browser: Browser) -> None:
    """Whatever makes a total less than complete, the page says what it is."""
    flat = home.household()
    old = NOW - timedelta(days=4)
    home.account(flat, "Old and unclear", place("A", UNKNOWN), checked=old)
    home.account(flat, "Never", checked=None)
    page = browser.get("/")
    reasons = part(page, "reasons")
    assert "Old and unclear" in reasons and "Never" in reasons and "1 bill" in reasons


# Overview: nothing to show yet


def test_without_households_the_next_step_is_shown(browser: Browser) -> None:
    page = browser.get("/")
    assert 'href="/accounts"' in part_html(page, "empty") and "household" in part(page, "empty")
    assert 'id="totals"' not in page.text


def test_without_accounts_the_next_step_is_shown(home: Home, browser: Browser) -> None:
    home.household()
    page = browser.get("/")
    assert "account" in part(page, "empty") and 'id="totals"' not in page.text


def test_an_empty_household_beside_a_full_one(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", OVERDUE))
    home.household("Cabin")
    assert "No accounts" in part(browser.get("/"), "household-cabin")
    page = browser.get("/?household=cabin")
    assert 'id="totals"' not in page.text and "0.00" not in part(page, "live")


def part_html(page: httpx.Response, element_id: str) -> str:
    start = page.text.index(f'id="{element_id}"')
    return page.text[start : page.text.index("</main>", start)]


# Households


def test_the_household_filter(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", place("Main", OVERDUE))
    home.account(home.household("Parents"), "Engie", place("Village", THIS_MONTH))
    page = browser.get("/?household=parents")
    assert "Village Street" in words(page) and "Main Street" not in words(page)
    assert "89.00" not in words(page)
    assert re.search(r'href="/\?household=parents"\s+aria-current="true"', page.text)
    assert "Main Street" in words(browser.get("/?household="))
    for path in ("/", "/bills"):
        assert browser.get(f"{path}?household=nobody").status_code == 404


def test_a_login_split_over_two_households(home: Home, browser: Browser) -> None:
    account = home.account(
        home.household(), "PPC", place("Main", OVERDUE), place("Village", THIS_MONTH)
    )
    parents = home.household("Parents")
    path = f"/accounts/{account}/locations/{home.location(account, 'Village')}"
    answer = submit(browser, "/accounts", path, household=parents)
    assert answer.headers["location"] == "/accounts?notice=location_moved"
    page = browser.get("/")
    assert "89.00 RON" in part(page, "household-home")
    assert "1,234.56" not in part(page, "household-home")
    assert "1,234.56 RON" in part(page, "household-parents")
    assert "Total due now 1,323.56 RON" in part(page, "totals")
    assert "Total due now 1,234.56 RON" in part(browser.get("/?household=parents"), "totals")
    # Following the account again.
    submit(browser, "/accounts", path, household="")
    assert "No accounts" in part(browser.get("/"), "household-parents")


# Bills


def test_every_bill_of_a_month_is_listed(home: Home, browser: Browser) -> None:
    everything = (OVERDUE, THIS_MONTH, UPCOMING, UNKNOWN, PAID)
    home.account(home.household(), "Digi", place("Main", *everything))
    page = browser.get("/bills")
    text = part(page, "bills")
    assert "Paid" in text and "33.00 RON" in text and "89.00 RON" in text
    assert "42.00" not in text
    assert "Data incomplete" in words(page)
    assert "42.00 RON" in part(browser.get("/bills?month=2027-01"), "bills")
    assert 'href="/bills?month=2027-01"' in page.text and "month=2026-11" in page.text
    assert "No bills" in words(browser.get("/bills?month=2025-01"))


@pytest.mark.parametrize("month", ["2026-13", "x", "0000-01", "9999-12", "2026-1", "-1", "٢٠٢٦-01"])
def test_an_impossible_month_is_not_found(browser: Browser, month: str) -> None:
    assert browser.get("/bills", params={"month": month}).status_code == 404


def test_bills_say_when_an_address_only_has_a_balance(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Engie", place("Main", balance=ron(9900)))
    assert "only a balance" in words(browser.get("/bills"))


# Paid by hand


def paid_form(site: Site, name: str, **changes: str) -> tuple[str, dict[str, str]]:
    bill_id = Home(site).bill(name)
    return f"/bills/{bill_id}/paid", {"paid": "1", "shown": "8900 RON of 8900 RON", **changes}


def test_a_bill_can_be_marked_as_paid_and_back(home: Home, browser: Browser, site: Site) -> None:
    home.account(home.household(), "Digi", place("Main", OVERDUE))
    path, form = paid_form(site, "late", next="/bills?month=2026-12")
    answer = submit(browser, "/bills", path, **form)
    assert answer.headers["location"] == "/bills?month=2026-12&notice=paid_set"
    assert "Marked as paid by hand" in part(browser.follow(answer), "bills")
    assert "Nothing to pay" in part(browser.get("/"), "totals")
    answer = submit(browser, "/bills", path, **form | {"paid": "0"})
    assert "Overdue" in part(browser.follow(answer), "bills")
    assert "89.00 RON" in part(browser.get("/"), "totals")


@pytest.mark.parametrize("remaining", [None, ron(5000)])
def test_a_total_that_changed_meanwhile_is_not_marked(
    home: Home, browser: Browser, remaining: Money | None
) -> None:
    def stored(total: int) -> LocationFacts:
        given = replace(bill("late", date(2026, 12, 15), remaining), total=ron(total))
        return place("Main", given)

    account = home.account(home.household(), "Digi", stored(10000))
    path = f"/bills/{home.bill('late')}/paid"
    page = browser.get("/bills")
    [shown] = re.findall(r'name="shown" value="([^"]*)"', page.text)
    form = {"paid": "1", "shown": shown, "csrf_token": csrf_in(page)}
    home.check(account, NOW, stored(25000))
    answer = browser.post(path, **form)
    assert "notice=paid_changed" in answer.headers["location"]
    assert home.repo.list_bills()[0].manual_paid_at is None
    # What the page shows now is what can be marked.
    [shown] = re.findall(r'name="shown" value="([^"]*)"', browser.get("/bills").text)
    answer = browser.post(path, **form | {"shown": shown})
    assert "notice=paid_set" in answer.headers["location"]


def test_an_amount_that_changed_meanwhile_is_not_marked(
    home: Home, browser: Browser, site: Site
) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    path, form = paid_form(site, "late")
    home.check(account, NOW, place("Main", bill("late", date(2026, 12, 15), ron(20000))))
    answer = submit(browser, "/bills", path, **form)
    assert "notice=paid_changed" in answer.headers["location"]
    assert "200.00 RON" in part(browser.get("/"), "totals")


# Changes


def submit(browser: Browser, page: str, path: str, **data: str) -> httpx.Response:
    return browser.post(path, csrf_token=csrf_in(browser.get(page)), **data)


def test_households_and_accounts_are_added(site: Site, browser: Browser) -> None:
    answer = submit(browser, "/accounts", "/households", name="  Părinți ")
    assert answer.headers["location"] == "/accounts?notice=household_added"
    [household] = site.repo.list_households()
    assert (household.name, household.slug) == ("Părinți", "parinti")
    answer = submit(
        browser,
        "/accounts",
        "/accounts",
        household=household.id,
        connector="simulated_sms",
        label="Digi",
    )
    [account] = site.repo.list_accounts()
    assert answer.headers["location"] == f"/accounts/{account.id}/signin"
    # Nothing can be checked before the first sign-in, so nothing should try.
    assert account.state is AccountState.ACTION_REQUIRED


@pytest.mark.parametrize("name", ["", "   ", "x" * 61, "a\nb", "a\u202eb"])
def test_unsuitable_names_are_refused(site: Site, browser: Browser, name: str) -> None:
    answer = submit(browser, "/accounts", "/households", name=name)
    assert answer.headers["location"] == "/accounts?notice=name_invalid"
    assert "60" in part(browser.follow(answer), "notice")
    assert site.repo.list_households() == []
    household = site.repo.add_household("Home").id
    form = {"household": household, "connector": "simulated", "label": name}
    answer = submit(browser, "/accounts", "/accounts", **form)
    assert answer.headers["location"] == "/accounts?notice=name_invalid"
    assert site.repo.list_accounts() == []


def test_repeated_spaces_in_names_do_not_count(site: Site, browser: Browser) -> None:
    submit(browser, "/accounts", "/households", name=" My   flat ")
    [household] = site.repo.list_households()
    assert household.name == "My flat"
    form = {"household": household.id, "connector": "simulated", "label": "Digi  at   home"}
    submit(browser, "/accounts", "/accounts", **form)
    [account] = site.repo.list_accounts()
    assert account.label == "Digi at home"
    # An account from before that may still have several.
    other = site.repo.add_account(household.id, "simulated", "Digi  two")
    for account_id, typed in ((account.id, "Digi   at home"), (other.id, "Digi two")):
        path = f"/accounts/{account_id}/delete"
        assert submit(browser, path, path, label=typed).status_code == 303
    assert site.repo.list_accounts() == []


def test_a_household_in_use_is_not_deleted(site: Site, home: Home, browser: Browser) -> None:
    flat = home.household()
    account = home.account(flat, "Digi", place("Main", OVERDUE))
    path = f"/households/{flat}/delete"
    answer = submit(browser, "/accounts", path)
    assert "still in use" in part(browser.follow(answer), "notice")
    site.repo.delete_account(account)
    submit(browser, "/accounts", path)
    assert site.repo.list_households() == []
    assert submit(browser, "/settings", path).status_code == 404


def test_deleting_an_account_needs_its_label(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Părinți Digi", place("Main", OVERDUE, PAID))
    path = f"/accounts/{account}/delete"
    text = words(browser.get(path))
    assert "2 bills" in text and "1 address" in text and "password" in text
    for wrong in ("", "digi", "Parinti Digi"):
        answer = submit(browser, path, path, label=wrong)
        assert answer.status_code == 422 and "label" in words(answer)
        assert len(site.repo.list_accounts()) == 1
    # Another device may compose the letters differently.
    answer = submit(browser, path, path, label=" Pa\u0306rint\u0326i Digi ")
    assert answer.headers["location"] == "/accounts?notice=account_deleted"
    assert site.repo.list_accounts() == [] and site.repo.list_bills() == []


def test_a_busy_account_is_not_deleted(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi")
    path = f"/accounts/{account}/delete"
    lock = site.services.runner.lock(account)
    site.run(lock.acquire())
    answer = submit(browser, path, path, label="Digi")
    assert "notice=account_busy" in answer.headers["location"]
    assert len(site.repo.list_accounts()) == 1
    lock.release()


def test_unknown_ids_are_not_found(site: Site, home: Home, browser: Browser) -> None:
    flat = home.household()
    account = home.account(flat, "Digi", place("Main", OVERDUE))
    other = home.account(flat, "Other", place("Other", UPCOMING))
    foreign = home.location(other, "Other")
    main = home.location(account, "Main")
    changes: list[tuple[str, dict[str, str]]] = [
        ("/households/x/delete", {}),
        ("/accounts", {"household": "x", "connector": "simulated", "label": "A"}),
        ("/accounts", {"household": flat, "connector": "x", "label": "A"}),
        ("/accounts/x/delete", {"label": "A"}),
        ("/accounts/x/check", {}),
        ("/accounts/x/signin", {}),
        ("/accounts/x/signin/answer", {}),
        ("/accounts/x/signin/restart", {}),
        ("/accounts/x/signin/anyway", {}),
        (f"/accounts/{account}/locations/{foreign}", {"household": flat}),
        (f"/accounts/{account}/locations/x", {"household": flat}),
        (f"/accounts/x/locations/{main}", {"household": flat}),
        (f"/accounts/{account}/locations/{main}", {"household": "x"}),
        ("/bills/x/paid", {"paid": "1", "shown": ""}),
    ]
    for path, form in changes:
        assert submit(browser, "/settings", path, **form).status_code == 404, path
    for path in ("/accounts/x/signin", "/accounts/x/delete"):
        assert browser.get(path).status_code == 404
    assert len(site.repo.list_accounts()) == 2
    # Asking about accounts that do not exist leaves nothing behind.
    assert "x" not in site.services.runner._locks


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example", "/\\evil", ""])
def test_a_change_never_leads_elsewhere(home: Home, browser: Browser, target: str) -> None:
    account = home.account(home.household(), "Digi")
    answer = submit(browser, "/settings", f"/accounts/{account}/check", next=target)
    assert answer.headers["location"].startswith("/?notice=")


# Check now


def test_check_now_runs_apart_from_the_request(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", checked=None, state=AccountState.NEW)
    site.services.vault.store(account, "session", {"token": "sim.normal.0"})
    answer = submit(browser, "/accounts", f"/accounts/{account}/check", next="/accounts")
    assert answer.headers["location"] == "/accounts?notice=check_started"
    site.settle()
    [run] = site.repo.list_runs(account, 5)
    assert run.outcome is RunOutcome.OK
    assert "125.50 RON" in words(browser.get("/"))


@pytest.mark.parametrize(
    ("state", "busy", "notice", "text"),
    [
        (AccountState.OK, False, "check_too_soon", "15 minutes"),
        (AccountState.ACTION_REQUIRED, False, "check_paused", "sign in"),
        (AccountState.INVALID_CREDENTIALS, False, "check_paused", "sign in"),
        (AccountState.OK, True, "account_busy", "Try again"),
    ],
)
def test_a_refused_check_is_explained(
    site: Site,
    home: Home,
    browser: Browser,
    state: AccountState,
    busy: bool,
    notice: str,
    text: str,
) -> None:
    account = home.account(home.household(), "Digi", state=state)
    lock = site.services.runner.lock(account)
    if busy:
        site.run(lock.acquire())
    answer = submit(browser, "/settings", f"/accounts/{account}/check", next="/accounts")
    assert answer.headers["location"] == f"/accounts?notice={notice}"
    assert text in part(browser.follow(answer), "notice")
    assert len(site.repo.list_runs(account, 5)) == 1


def test_a_check_beyond_the_limit_is_explained(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", checked=None)
    waiting = asyncio.Event()

    async def fill() -> None:
        for name in ("a", "b", "c"):
            site.services.scheduler._tasks[name] = asyncio.create_task(_wait(waiting))

    site.run(fill())
    answer = submit(browser, "/settings", f"/accounts/{account}/check")
    assert "notice=check_not_now" in answer.headers["location"]
    waiting.set()
    site.settle()


async def _wait(event: asyncio.Event) -> None:
    await event.wait()


# Refreshing without a click


def test_a_page_refreshes_itself_only_while_something_runs(
    site: Site, home: Home, browser: Browser
) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    for path in ("/", "/accounts"):
        assert "hx-get" not in browser.get(path).text
    lock = site.services.runner.lock(account)
    site.run(lock.acquire())
    for path in ("/", "/accounts", f"/accounts/{account}/signin"):
        page = browser.get(f"{path}?notice=check_started")
        assert f'hx-get="{path}?poll=1"' in page.text
        # Without scripts there is a link that does the same.
        assert f'href="{path}"' in page.text
        again = browser.get(f"{path}?poll=1", headers=HX)
        assert f'hx-get="{path}?poll=2"' in again.text and "<main" not in again.text
        last = browser.get(f"{path}?poll=120", headers=HX)
        assert "hx-get" not in last.text and "<main" in last.text
        # Opened as a page, it is one.
        assert "<main" in browser.get(f"{path}?poll=5").text
    lock.release()
    done = browser.get("/?poll=3", headers=HX)
    assert "hx-get" not in done.text and "Main Street" in part(done, "live")
    assert done.headers["hx-retarget"] == done.headers["hx-reselect"] == "#live"


def test_polling_keeps_the_household(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    site.run(site.services.runner.lock(account).acquire())
    assert 'hx-get="/?household=home&amp;poll=1"' in browser.get("/?household=home").text


def test_errors_are_shown_through_htmx(site: Site, home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi")
    answers = [
        browser.get("/nothing", headers=HX),
        browser.send("POST", "/accounts/x/check", headers=HX),
        browser.send("POST", "/signout", headers=HX | {"origin": "https://evil.example"}),
    ]
    assert [answer.status_code for answer in answers] == [404, 403, 403]
    for answer in answers:
        assert answer.headers["hx-retarget"] == answer.headers["hx-reselect"] == "main"
        assert answer.headers["hx-reswap"] == "outerHTML"
        assert "<main" in answer.text
    assert "hx-retarget" not in browser.get("/nothing").headers


def test_a_session_that_ended_leads_to_sign_in_through_htmx(site: Site, browser: Browser) -> None:
    site.repo.delete_old_sessions(NOW, NOW)
    # A redirect would be followed quietly and show the wrong thing.
    answer = browser.get("/accounts?poll=3", headers=HX)
    assert answer.status_code == 401
    assert answer.headers["hx-redirect"] == "/signin?next=%2Faccounts"


# Health and settings


def test_health_lists_accounts_without_private_data(
    site: Site, home: Home, browser: Browser
) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    later = NOW + timedelta(hours=1)
    refused = ErrorCategory.BLOCKED
    home.check(account, later, outcome=RunOutcome.FAILED, category=refused)
    home.repo.set_state(account, AccountState.FAILING)
    home.account(home.household("Parents"), "Never", checked=None, state=AccountState.NEW)
    site.wait(hours=2)
    text = words(browser.get("/health"))
    assert "Digi" in text and "Never" in text
    assert "23 Dec 2026, 11:00" in text and "23 Dec 2026, 10:00" in text
    assert "refuses" in text
    for private in ("Main Street", "89", "N-late", "15 Dec"):
        assert private not in text


def row(page: httpx.Response, name: str) -> str:
    """What the health page says beside a name."""
    found = re.search(rf"(?s)<dt>{name}</dt>\s*<dd>(.*?)</dd>", page.text)
    assert found is not None
    return words(found[1])


@pytest.mark.parametrize(
    ("outcome", "problem"),
    [
        (RunOutcome.OK, "None"),
        (RunOutcome.PARTIAL, "Part of the data could not be read."),
        (RunOutcome.FAILED, "Something went wrong in Bill Collector itself."),
        (RunOutcome.INTERRUPTED, "The check was interrupted."),
    ],
)
def test_health_names_problems_without_a_category(
    home: Home, browser: Browser, outcome: RunOutcome, problem: str
) -> None:
    account = home.account(home.household(), "Digi", checked=None)
    home.check(account, NOW, place("Main", PAID), outcome=outcome)
    assert row(browser.get("/health"), "Problem").startswith(problem)


def test_health_of_an_account_that_was_never_checked(home: Home, browser: Browser) -> None:
    home.account(home.household(), "Digi", checked=None, state=AccountState.NEW)
    page = browser.get("/health")
    assert row(page, "Last check") == "Never"
    assert row(page, "Problem") == "None"


def test_settings_show_nothing_secret(tmp_path: Path) -> None:
    key_file = tmp_path / "private-key-location"
    data = tmp_path / "data"
    with open_site(data, key_file=key_file, allowed_hosts=["127.0.0.1", "bills.lan"]) as site:
        browser = site.browser()
        browser.sign_in()
        page = browser.get("/settings")
        assert "bills.lan" in words(page) and "06:00" in words(page)
        assert "private-key-location" not in page.text and "key file" in words(page)
        assert 'href="?lang=ro"' in page.text


def change_password(browser: Browser, current: str, new: str, repeat: str) -> httpx.Response:
    form = {"current_password": current, "password": new, "password_repeat": repeat}
    return submit(browser, "/settings", "/settings", **form)


NEXT = "another long password"


def test_a_new_password_ends_all_sessions(site: Site, browser: Browser) -> None:
    other = site.browser()
    other.sign_in()
    answer = change_password(browser, RIGHT, NEXT, NEXT)
    assert (answer.status_code, answer.headers["location"]) == (303, "/signin")
    assert browser.cookie("session") is None
    assert other.get("/").headers["location"] == "/signin"
    assert site.browser().sign_in(RIGHT).status_code == 401
    # The browser that changed it stays known, so strangers cannot lock it out.
    for _ in range(5):
        site.browser().sign_in("wrong")
    assert site.browser().sign_in(NEXT).status_code == 429
    assert browser.sign_in(NEXT).status_code == 303


def test_the_current_password_is_required_and_throttled(site: Site, browser: Browser) -> None:
    before = site.repo.admin_password_hash()
    for _ in range(5):
        answer = change_password(browser, "wrong", NEXT, NEXT)
        assert answer.status_code == 401
        assert NEXT not in answer.text
    answer = change_password(browser, RIGHT, NEXT, NEXT)
    assert answer.status_code == 429 and answer.headers["retry-after"] == "30"
    assert site.repo.admin_password_hash() == before
    # The same throttle as for signing in.
    assert browser.sign_in(RIGHT).status_code == 429
    assert browser.get("/").status_code == 303


def test_an_unsuitable_new_password_is_refused(site: Site, browser: Browser) -> None:
    before = site.repo.admin_password_hash()
    for new, repeat in (("short", "short"), (NEXT, "different password")):
        assert change_password(browser, RIGHT, new, repeat).status_code == 422
    assert site.repo.admin_password_hash() == before


# Every page


def test_provider_text_is_shown_as_text(home: Home, browser: Browser) -> None:
    account = home.account(home.household(HOSTILE), HOSTILE, checked=None)
    facts = BillFacts(HOSTILE, HOSTILE, None, TODAY, None, None, provider_status=HOSTILE)
    late = BillFacts("2", HOSTILE, None, TODAY, ron(5), ron(5), provider_status=HOSTILE)
    old = LocationFacts("old", "\u202e" + HOSTILE * 50, (late,), ron(3))
    home.check(account, NOW - timedelta(days=9), old)
    home.check(account, NOW, LocationFacts(HOSTILE, HOSTILE, (facts, late), ron(1)))
    for path in ("/", "/bills", "/accounts", "/health", f"/accounts/{account}/delete"):
        page = browser.get(path)
        assert page.status_code == 200
        assert not re.search(r"<script(?! src=\"/static/)|<img", page.text), path
        # A direction character could make the text beside it read differently.
        assert "\u202e" not in page.text
    assert escape("<script>alert(1)</script>", quote=False) in browser.get("/").text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Main\tStreet\r\n 5", "Main Street 5"),
        ("Main\u00a0Street\u202f5", "Main Street 5"),
        ("Main\x00\u202e Street\u200b", "Main Street"),
        ("  Main   Street ", "Main Street"),
        ("Main \u200b Street", "Main Street"),
        ("x" * 121, "x" * 119 + "…"),
    ],
)
def test_provider_text_keeps_its_words_apart(text: str, shown: str) -> None:
    assert clean(text) == shown


def test_every_page_with_a_form_names_this_site_as_its_referrer(
    site: Site, home: Home, browser: Browser
) -> None:
    account, location = gone(home)
    params = {"{account_id}": account, "{location_id}": location, "{what}": "location"}

    def filled(path: str) -> str:
        for name, value in params.items():
            path = path.replace(name, value)
        return path

    seen = set()
    visitor = site.browser()
    for route in iter_route_contexts(site.app.routes):
        path = route.path or ""
        if not route.methods or "GET" not in route.methods or path == "/healthz":
            continue
        who = visitor if path in ("/signin", "/setup") else browser
        page = who.get(filled(path))
        assert "{" not in filled(path), "give this route its parameters"
        if page.status_code == 303:
            assert path == "/setup"
            continue
        assert page.status_code == 200, path
        if "<form" in page.text:
            seen.add(path)
            assert '<meta name="referrer" content="same-origin">' in page.text, path
            assert "csrf_token" in page.text, path
        # Nothing the content security policy forbids, and nothing from elsewhere.
        assert not re.search(r"<style|\sstyle=|\son\w+=|hx-on|<script(?! src=\"/static)", page.text)
        assert not re.search(r'(?:src|href|action)="(?:https?:)?//', page.text), path
        romanian = who.get(filled(path) + "?lang=ro")
        assert '<html lang="ro">' in romanian.text
        who.get("/signin?lang=en")
    assert {"/", "/accounts", "/bills", "/settings", "/health", "/signin"} <= seen
    assert {"/accounts/{account_id}/signin", "/accounts/{account_id}/delete"} <= seen
    assert "/accounts/{account_id}/locations/{location_id}/stop/{what}" in seen


def test_every_form_works_without_scripts(site: Site, home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", place("Main", OVERDUE))
    for path in ("/", "/bills", "/accounts", f"/accounts/{account}/signin", "/settings"):
        for form in re.findall(r"(?s)<form[^>]*>.*?</form>", browser.get(path).text):
            assert 'method="post"' in form, path
            assert "<button" in form and 'name="csrf_token"' in form, path


def test_the_menu_is_only_for_the_administrator(site: Site, browser: Browser) -> None:
    page = browser.get("/bills")
    assert re.search(r'href="/bills"\s+aria-current="page"', page.text)
    assert "<nav" in page.text and LOCAL not in page.text
    assert 'href="/accounts"' not in site.browser().get("/signin").text


def test_an_unknown_notice_shows_nothing(browser: Browser) -> None:
    page = browser.get("/accounts", params={"notice": HOSTILE})
    assert 'id="notice"' not in page.text and "alert(1)" not in part(page, "live")


def test_the_attack_scan_notices_a_real_provider(site: Site, browser: Browser) -> None:
    site.repo.add_household("Home")
    assert not_simulated(browser.get("/accounts").text) == []
    real = SimulatedConnector()
    real.manifest = replace(real.manifest, id="example")
    site.services.registry._connectors["example"] = real
    assert not_simulated(browser.get("/accounts").text) == ["example"]


# A provider that is switched off

OFF = {
    "en": (
        "The provider is switched off",
        "Not checked, because the provider is switched off: Old.",
        "The check did not start: the provider of this account is switched off.",
        "Switch the provider on again to check the account.",
    ),
    "ro": (
        "Furnizorul este dezactivat",
        "Neverificate, deoarece furnizorul este dezactivat: Old.",
        "Verificarea nu a pornit: furnizorul acestui cont este dezactivat.",
        "Activați din nou furnizorul pentru a verifica contul.",
    ),
}


@pytest.mark.parametrize("language", sorted(OFF))
@pytest.mark.parametrize(
    "state", [AccountState.OK, AccountState.FAILING, AccountState.ACTION_REQUIRED]
)
def test_a_switched_off_provider_is_said_instead_of_asking_for_a_sign_in(
    site: Site, home: Home, browser: Browser, language: str, state: AccountState
) -> None:
    flat = home.household()
    account = home.account(flat, "Old", place("Main", OVERDUE), state=state, connector="gone")
    said, reason, notice, step = OFF[language]
    signin = f'href="/accounts/{account}/signin">{"Sign in" if language == "en" else "Conect"}'
    for path in ("/", "/accounts", "/health"):
        page = browser.get(f"{path}?lang={language}")
        assert said in words(page)
        assert signin not in page.text
    overview = browser.get(f"/?lang={language}")
    assert reason in part(overview, "reasons")
    # What is owed stays in the totals.
    assert "89" in part(overview, "totals")
    assert step in words(browser.get(f"/health?lang={language}"))
    answer = submit(browser, "/", f"/accounts/{account}/check")
    assert answer.headers["location"] == "/?notice=check_off"
    assert notice in part(browser.follow(answer), "notice")
    assert len(home.repo.list_runs(account, 10)) == 1
    assert home.repo.list_accounts()[0].state is state


def test_a_refusal_of_a_switched_off_provider_asks_for_no_sign_in(
    home: Home, browser: Browser
) -> None:
    account = home.account(home.household(), "Old", place("Main", OVERDUE), connector="gone")
    run = home.repo.start_run(account, NOW)
    home.repo.finish_run(run, RunOutcome.FAILED, ErrorCategory.BLOCKED, 0, NOW)
    found = part(browser.get("/"), "reasons")
    assert "switched off" in found and "sign in" not in found


# The login limit, and checking during a refusal


def signed_out(site: Site, home: Home, state: AccountState = AccountState.OK) -> str:
    """An account whose next check has to sign in."""
    account = home.account(home.household(), "Digi", place("Main", PAID), state=state)
    site.services.vault.store(
        account, "credentials", {"username": "demo", "password": "x", "scenario": "normal"}
    )
    return account


def logins(site: Site) -> int:
    connector = site.services.registry.get("simulated")
    assert isinstance(connector, SimulatedConnector)
    return connector.provider.logins


def refused(site: Site, home: Home, account: str) -> None:
    home.check(account, site.now, outcome=RunOutcome.FAILED, category=ErrorCategory.BLOCKED)
    site.wait(minutes=20)


def offered(page: httpx.Response) -> dict[str, str]:
    """What the form of "Check anyway" sends."""
    found = re.search(r'(?s)action="[^"]*/check/anyway".*?</form>', page.text)
    assert found is not None, "the page does not offer to check anyway"
    fields = dict(re.findall(r'name="(\w+)" value="([^"]*)"', found[0]))
    return fields


def anyway(browser: Browser, account: str, form: dict[str, str]) -> httpx.Response:
    return browser.post(f"/accounts/{account}/check/anyway", **form)


@pytest.mark.parametrize("target", ["/", "/accounts"])
def test_check_now_during_a_refusal_sends_nothing_and_offers_to_check_anyway(
    site: Site, home: Home, browser: Browser, target: str
) -> None:
    account = signed_out(site, home)
    refused(site, home, account)
    answer = submit(browser, target, f"/accounts/{account}/check", next=target)
    assert "notice=check_held" in answer.headers["location"]
    site.settle()
    assert logins(site) == 0 and len(site.repo.list_runs(account, 10)) == 2
    page = browser.follow(answer)
    # Six hours after the refusal at 10:00 in Bucharest.
    assert "refused" in part(page, "notice") and "23 Dec 2026, 16:00" in part(page, "notice")
    done = anyway(browser, account, offered(page))
    assert done.headers["location"] == f"{target}?notice=check_started"
    site.settle()
    assert logins(site) == 1 and len(site.repo.list_runs(account, 10)) == 3
    # The cooldown holds for it as for any other check.
    again = anyway(browser, account, offered(page))
    assert again.headers["location"] == f"{target}?notice=check_too_soon"
    site.settle()
    assert len(site.repo.list_runs(account, 10)) == 3


def test_an_old_page_does_not_check_during_a_later_refusal(
    site: Site, home: Home, browser: Browser
) -> None:
    account = signed_out(site, home)
    refused(site, home, account)
    old = offered(browser.follow(submit(browser, "/", f"/accounts/{account}/check")))
    refused(site, home, account)
    answer = anyway(browser, account, old)
    assert "notice=check_held" in answer.headers["location"]
    site.settle()
    assert logins(site) == 0
    # The page now shows the later one, and that can be confirmed.
    anyway(browser, account, offered(browser.follow(answer)))
    site.settle()
    assert logins(site) == 1


def test_the_offer_goes_with_the_refusal(site: Site, home: Home, browser: Browser) -> None:
    account = signed_out(site, home)
    refused(site, home, account)
    answer = submit(browser, "/", f"/accounts/{account}/check")
    site.wait(hours=6)
    browser.sign_in()
    page = browser.follow(answer)
    assert "/check/anyway" not in page.text and 'id="notice"' not in page.text
    for path in ("/?notice=check_held", "/?notice=check_held&about=x"):
        assert "/check/anyway" not in browser.get(path).text


def test_checking_anyway_needs_the_token(site: Site, home: Home, browser: Browser) -> None:
    account = signed_out(site, home)
    refused(site, home, account)
    form = offered(browser.follow(submit(browser, "/", f"/accounts/{account}/check")))
    del form["csrf_token"]
    assert anyway(browser, account, form).status_code == 403
    assert browser.get(f"/accounts/{account}/check/anyway").status_code == 405
    assert logins(site) == 0


@pytest.mark.parametrize(
    ("language", "said", "why"),
    [
        ("en", "Digi was not checked.", "at most 3 times"),
        ("ro", "Digi nu a fost verificat.", "cel mult 3 ori"),
    ],
)
def test_a_check_stopped_by_the_login_limit_says_from_when(
    site: Site, home: Home, browser: Browser, language: str, said: str, why: str
) -> None:
    account = signed_out(site, home)
    # Past the cooldown of the check that made the account.
    site.wait(minutes=16)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    submit(browser, "/", f"/accounts/{account}/check")
    site.settle()
    assert logins(site) == 0
    for path, text in (
        ("/", lambda page: part(page, "reasons")),
        ("/bills", lambda page: part(page, "reasons")),
        ("/accounts", words),
        ("/health", words),
    ):
        found = text(browser.get(f"{path}?lang={language}"))
        assert why in found and "10:31" in found, path
    assert said in part(browser.get(f"/?lang={language}"), "reasons")


def test_after_the_limit_a_stopped_check_still_counts_as_a_problem(
    site: Site, home: Home, browser: Browser
) -> None:
    account = signed_out(site, home)
    run = home.repo.start_run(account, NOW)
    home.repo.finish_run(run, RunOutcome.FAILED, ErrorCategory.LOGIN_LIMIT, 0, NOW)
    assert "last check had problems: Digi" in part(browser.get("/"), "reasons")
    assert "tried too often" in row(browser.get("/health"), "Problem")


@pytest.mark.parametrize(
    "state", [AccountState.FAILING, AccountState.ACTION_REQUIRED, AccountState.INVALID_CREDENTIALS]
)
def test_a_switched_off_account_that_failed_still_counts_as_a_problem(
    home: Home, browser: Browser, state: AccountState
) -> None:
    home.account(home.household(), "Old", place("Main", OVERDUE), state=state, connector="gone")
    found = part(browser.get("/"), "reasons")
    assert "switched off" in found and "last check had problems: Old" in found


COMBINED = {
    "en": ("refused", "was not checked", "Signing in was tried too often", "at most 3 times"),
    "ro": ("refuzat", "nu a fost verificat", "a fost încercată prea des", "cel mult 3 ori"),
}


@pytest.mark.parametrize("language", sorted(COMBINED))
def test_a_refusal_and_the_limit_are_both_told_with_the_later_time(
    site: Site, home: Home, browser: Browser, language: str
) -> None:
    refusal, unchecked, waiting, limit = COMBINED[language]
    account = signed_out(site, home, AccountState.FAILING)
    refused(site, home, account)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    held = browser.follow(submit(browser, "/", f"/accounts/{account}/check"))
    anyway(browser, account, offered(held))
    site.settle()
    assert site.repo.list_runs(account, 1)[0].category == ErrorCategory.LOGIN_LIMIT

    def told(path: str) -> str:
        page = browser.get(f"{path}?lang={language}")
        return part(page, "reasons") if path == "/" else words(page)

    for path in ("/", "/accounts", "/health"):
        found = told(path)
        assert refusal in found and limit in found, path
        # The limit ends at 10:35, the refusal holds until 16:00.
        assert "16:00" in found and "10:35" not in found, path
    assert unchecked in told("/")
    # The limit is over, the refusal holds on.
    site.wait(minutes=16)
    for path in ("/", "/accounts", "/health"):
        found = told(path)
        # The overview names the next automatic check, which is not before the end.
        moment = "24 " if path == "/" else "16:00"
        assert refusal in found and moment in found, path
        assert limit not in found and waiting not in found, path


def test_check_now_works_at_the_promised_minute(site: Site, home: Home, browser: Browser) -> None:
    account = signed_out(site, home)
    site.wait(minutes=16)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    site.wait(minutes=10)
    submit(browser, "/", f"/accounts/{account}/check")
    site.settle()
    assert "from 23 Dec 2026, 10:31" in part(browser.get("/"), "reasons")
    site.wait(minutes=5)
    answer = submit(browser, "/", f"/accounts/{account}/check")
    assert answer.headers["location"] == "/?notice=check_started"
    site.settle()
    assert logins(site) == 1


def test_the_promised_time_includes_the_wait_after_a_sign_in(
    site: Site, home: Home, browser: Browser
) -> None:
    account = signed_out(site, home)
    site.wait(minutes=16)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    site.wait(minutes=10)
    home.repo.begin_sign_in(account, site.now)
    home.check(account, site.now, outcome=RunOutcome.FAILED, category=ErrorCategory.LOGIN_LIMIT)
    # The limit ends at 10:31, the cooldown of that sign-in at 10:41.
    assert "10:41" in part(browser.get("/"), "reasons")


def test_health_no_longer_says_to_wait_once_the_limit_is_over(home: Home, browser: Browser) -> None:
    account = home.account(home.household(), "Digi", checked=None)
    home.check(account, NOW, outcome=RunOutcome.FAILED, category=ErrorCategory.LOGIN_LIMIT)
    problem = row(browser.get("/health"), "Problem")
    assert problem.startswith("The last check sent no password")
    assert "Wait" not in problem


def test_checking_anyway_with_success_ends_the_refusal(
    site: Site, home: Home, browser: Browser
) -> None:
    account = signed_out(site, home)
    refused(site, home, account)
    held = browser.follow(submit(browser, "/", f"/accounts/{account}/check"))
    anyway(browser, account, offered(held))
    site.settle()
    assert site.services.scheduler.held_until(account) is None
    site.wait(minutes=16)
    answer = submit(browser, "/", f"/accounts/{account}/check")
    assert answer.headers["location"] == "/?notice=check_started"
    site.settle()


@pytest.mark.parametrize(
    ("language", "said"),
    [
        ("en", "You can check again from 23 Dec 2026, 10:31."),
        ("ro", "Puteți verifica din nou de la 23 dec. 2026, 10:31."),
    ],
)
def test_check_now_while_limited_says_from_when(
    site: Site, home: Home, browser: Browser, language: str, said: str
) -> None:
    account = signed_out(site, home)
    site.wait(minutes=16)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    submit(browser, "/", f"/accounts/{account}/check")
    site.settle()
    site.wait(minutes=1)
    answer = submit(browser, "/", f"/accounts/{account}/check")
    assert answer.headers["location"] == f"/?notice=check_limited&about={account}"
    site.settle()
    assert len(site.repo.list_runs(account, 10)) == 2
    assert said in part(browser.get(f"{answer.headers['location']}&lang={language}"), "notice")
    site.wait(minutes=14)
    assert 'id="notice"' not in browser.get(answer.headers["location"]).text


def test_check_anyway_while_limited_says_from_when(
    site: Site, home: Home, browser: Browser
) -> None:
    account = signed_out(site, home, AccountState.FAILING)
    refused(site, home, account)
    for _ in range(3):
        site.services.runner.attempts.add(account)
    form = offered(browser.follow(submit(browser, "/", f"/accounts/{account}/check")))
    anyway(browser, account, form)
    site.settle()
    answer = anyway(browser, account, form)
    assert answer.headers["location"] == f"/?notice=check_limited&about={account}"
    assert "10:35" in part(browser.follow(answer), "notice")
    for about in ("", "&about=x"):
        assert 'id="notice"' not in browser.get(f"/?notice=check_limited{about}").text


# Addresses and balances the owner no longer wants counted

HOUR = timedelta(hours=1)
NEW_ID = place("Flat", OVERDUE)


def gone(home: Home, *old: BillFacts, balance: Money | None = None) -> tuple[str, str]:
    """An account with an address that the latest check no longer reported."""
    account = home.account(
        home.household(),
        "Digi",
        place("Gone", *(old or (THIS_MONTH, UNKNOWN)), balance=balance),
        checked=NOW - 2 * HOUR,
    )
    home.check(account, NOW - HOUR, NEW_ID)
    return account, home.location(account, "Gone")


def stop_page(account: str, location: str, what: str = "location") -> str:
    return f"/accounts/{account}/locations/{location}/stop/{what}"


def stop_form(browser: Browser, path: str) -> dict[str, str]:
    page = browser.get(path)
    assert page.status_code == 200, path
    return dict(re.findall(r'name="(shown|csrf_token)" value="([^"]*)"', page.text))


def test_stop_counting_is_offered_only_for_what_the_provider_dropped(
    home: Home, browser: Browser
) -> None:
    account, location = gone(home)
    page = browser.get("/accounts")
    assert f'href="{stop_page(account, location)}"' in page.text
    kept = home.location(account, "Flat")
    assert stop_page(account, kept) not in page.text
    assert stop_page(account, location, "balance") not in page.text
    refused = browser.get(stop_page(account, kept))
    assert refused.headers["location"] == "/accounts?notice=dismiss_refused"
    answer = submit(browser, "/settings", stop_page(account, kept), shown="")
    assert answer.headers["location"] == "/accounts?notice=dismiss_refused"
    assert home.repo.list_locations(account)[0].dismissed is None


def test_an_old_address_is_dismissed_after_a_confirmation_and_counted_again(
    home: Home, browser: Browser
) -> None:
    account, location = gone(home)
    asked = browser.get(stop_page(account, location))
    assert "1,234.56 RON" in words(asked)
    assert "amount that is not known" in words(asked)
    assert "Gone Street" in words(asked)
    assert "Total due now 1,323.56 RON" in part(browser.get("/"), "totals")

    path = stop_page(account, location)
    answer = browser.post(path, **stop_form(browser, path))
    assert answer.headers["location"] == "/accounts?notice=dismissed"
    assert "no longer counted" in part(browser.follow(answer), "notice")
    overview = browser.get("/")
    totals = part(overview, "totals")
    assert "Total due now 89.00 RON" in totals and "Data complete" in totals
    assert "unknown" not in totals
    left_out = part(overview, "home-not-counted")
    assert "Gone Street" in left_out and "Not counted" in left_out and "Count again" in left_out
    assert "Gone Street" not in part(overview, "home-overdue")
    assert "Not counted" in part(browser.get("/bills?month=2026-12"), "bills")
    listed = browser.get("/accounts")
    assert stop_page(account, location) not in listed.text
    assert "Not counted" in words(listed)

    path = f"/accounts/{account}/locations/{location}/count"
    answer = submit(browser, "/", path, next="/")
    assert answer.headers["location"] == "/?notice=counted_again"
    assert "1,323.56 RON" in part(browser.follow(answer), "totals")


def test_what_changed_since_the_confirmation_is_shown_again(home: Home, browser: Browser) -> None:
    account, location = gone(home)
    form = stop_form(browser, stop_page(account, location))
    raised = bill("now", date(2026, 12, 28), ron(200000))
    home.check(account, NOW, place("Gone", raised), outcome=RunOutcome.PARTIAL)
    home.check(account, NOW + timedelta(seconds=30), NEW_ID)
    home.site.wait(minutes=1)
    answer = browser.post(stop_page(account, location), **form)
    assert answer.status_code == 409
    assert "2,000.00 RON" in words(answer) and "has changed" in words(answer)
    assert home.repo.list_locations(account)[1].dismissed is None
    again = dict(re.findall(r'name="(shown|csrf_token)" value="([^"]*)"', answer.text))
    assert browser.post(stop_page(account, location), **again).status_code == 303


def test_a_balance_is_dismissed_after_a_confirmation(home: Home, browser: Browser) -> None:
    account = home.account(
        home.household(),
        "Digi",
        place("Main", OVERDUE, UNKNOWN, balance=ron(50000)),
        checked=NOW - 2 * HOUR,
    )
    home.check(account, NOW - HOUR, place("Main", OVERDUE, UNKNOWN))
    location = home.location(account, "Main")
    path = stop_page(account, location, "balance")
    assert f'href="{path}"' in browser.get("/accounts").text
    asked = words(browser.get(path))
    assert "500.00 RON" in asked and "89.00 RON" in asked and "not known" in asked
    answer = browser.post(path, **stop_form(browser, path))
    assert answer.headers["location"] == "/accounts?notice=dismissed"
    overview = browser.get("/")
    assert "89.00 RON" in part(overview, "totals") and "500.00" not in part(overview, "totals")
    left_out = part(overview, "home-not-counted")
    assert "500.00 RON" in left_out and "Count again" in left_out


@pytest.mark.parametrize("language", ["en", "ro"])
def test_the_confirmation_is_in_both_languages(home: Home, browser: Browser, language: str) -> None:
    account, location = gone(home, balance=ron(700))
    page = browser.get(f"{stop_page(account, location)}?lang={language}")
    assert f'<html lang="{language}">' in page.text
    assert ("1,234.56 RON" if language == "en" else "1.234,56 RON") in words(page)


def test_dismissing_needs_the_token_and_things_that_exist(home: Home, browser: Browser) -> None:
    account, location = gone(home)
    other = home.account(home.household("Else"), "Other", place("Other", UPCOMING))
    foreign = home.location(other, "Other")
    for path in (stop_page(account, location), f"/accounts/{account}/locations/{location}/count"):
        assert browser.post(path, shown="").status_code == 403
    for path in (
        stop_page("x", location),
        stop_page(account, "x"),
        stop_page(account, foreign),
        stop_page(account, location, "bills"),
    ):
        assert browser.get(path).status_code == 404, path
        assert submit(browser, "/settings", path, shown="").status_code == 404, path
    unknown = (f"{account}/locations/x", f"x/locations/{location}")
    for path in (f"/accounts/{ids}/count" for ids in unknown):
        assert submit(browser, "/settings", path).status_code == 404, path


def test_an_address_left_without_anything_by_a_dismissal_says_why(
    home: Home, browser: Browser
) -> None:
    account = home.account(
        home.household(), "Digi", place("Main", balance=ron(500)), checked=NOW - 2 * HOUR
    )
    home.check(account, NOW - HOUR, place("Main"))
    path = stop_page(account, home.location(account, "Main"), "balance")
    browser.post(path, **stop_form(browser, path))
    reasons = part(browser.get("/"), "reasons")
    assert "its balance is not counted" in reasons and "neither bills nor" not in reasons


def test_a_bill_that_is_not_counted_asks_for_no_attention(home: Home, browser: Browser) -> None:
    late = place("Gone", bill("left", date(2026, 12, 15), ron(5500)))
    account = home.account(home.household(), "Digi", late, checked=NOW - 3 * HOUR)
    # The address was last reported without the bill, and then not at all.
    home.check(account, NOW - 2 * HOUR, place("Gone"))
    home.check(account, NOW - HOUR, NEW_ID)
    location = home.location(account, "Gone")
    before = part(browser.get("/bills?month=2026-12"), f"bill-{home.bill('left')}")
    assert "Overdue" in before and "please check" in before
    path = stop_page(account, location)
    browser.post(path, **stop_form(browser, path))
    after = part(browser.get("/bills?month=2026-12"), f"bill-{home.bill('left')}")
    assert "Not counted" in after and "55.00 RON" in after
    assert "Overdue" not in after and "please check" not in after


def test_the_confirmation_names_a_balance_that_is_not_what_counts(
    home: Home, browser: Browser
) -> None:
    account, location = gone(home, OVERDUE, balance=ron(90000))
    asked = words(browser.get(stop_page(account, location)))
    assert "89.00 RON" in asked
    assert "last balance" in asked and "900.00 RON" in asked and "23 Dec 2026" in asked


def test_a_balance_that_is_what_counts_is_not_named_twice(home: Home, browser: Browser) -> None:
    account, location = gone(home, OVERDUE, balance=ron(8900))
    assert "last balance" not in words(browser.get(stop_page(account, location)))


@pytest.mark.parametrize("what", ["location", "balance"])
@pytest.mark.parametrize("given", [ron(95000), ron(90000)], ids=["changed", "given-again"])
def test_a_balance_given_since_the_confirmation_needs_another_look(
    home: Home, browser: Browser, what: str, given: Money
) -> None:
    old = place("Gone", OVERDUE, balance=ron(90000))
    account = home.account(home.household(), "Digi", old, checked=NOW - 3 * HOUR)
    home.check(account, NOW - 2 * HOUR, place("Gone", OVERDUE), NEW_ID)
    home.check(account, NOW - HOUR, NEW_ID)
    location = home.location(account, "Gone")
    path = stop_page(account, location, what)
    form = stop_form(browser, path)
    # Given once more, and then left out again in the same ways.
    again = place("Gone", OVERDUE, balance=given)
    home.check(account, NOW, again, outcome=RunOutcome.PARTIAL)
    home.check(account, NOW + HOUR / 60, place("Gone", OVERDUE), NEW_ID)
    home.check(account, NOW + HOUR / 30, NEW_ID)
    home.site.wait(minutes=5)
    answer = browser.post(path, **form)
    assert answer.status_code == 409
    assert home.repo.list_locations(account)[1].dismissed is None


@pytest.mark.parametrize("what", ["location", "balance"])
@pytest.mark.parametrize("language", ["en", "ro"])
def test_the_confirmation_says_that_it_may_still_be_owed(
    home: Home, browser: Browser, what: str, language: str
) -> None:
    old = place("Gone", OVERDUE, balance=ron(90000))
    account = home.account(home.household(), "Digi", old, checked=NOW - 3 * HOUR)
    home.check(account, NOW - 2 * HOUR, place("Gone", OVERDUE), NEW_ID)
    home.check(account, NOW - HOUR, NEW_ID)
    path = stop_page(account, home.location(account, "Gone"), what)
    text = words(browser.get(f"{path}?lang={language}"))
    said = {
        "en": ("Nothing changes at the provider", "may still be owed", "check with the provider"),
        "ro": ("La furnizor nu se schimbă nimic", "poate fi încă datorat", "la furnizor"),
    }[language]
    assert all(part in text for part in said), text
    if what == "location":
        when = {"en": ("left it", "new entry"), "ro": ("v-ați mutat", "intrare nouă")}[language]
        assert all(part in text for part in when), text


@pytest.mark.parametrize("what", ["location", "balance"])
def test_a_second_click_is_answered_like_the_first(home: Home, browser: Browser, what: str) -> None:
    old = place("Gone", OVERDUE, balance=ron(90000))
    account = home.account(home.household(), "Digi", old, checked=NOW - 3 * HOUR)
    home.check(account, NOW - 2 * HOUR, place("Gone", OVERDUE), NEW_ID)
    home.check(account, NOW - HOUR, NEW_ID)
    path = stop_page(account, home.location(account, "Gone"), what)
    form = stop_form(browser, path)
    for _ in range(2):
        answer = browser.post(path, **form)
        assert answer.headers["location"] == "/accounts?notice=dismissed"


def test_a_dismissed_address_shows_the_amount_left_out(home: Home, browser: Browser) -> None:
    account, location = gone(home)
    path = stop_page(account, location)
    browser.post(path, **stop_form(browser, path))
    left_out = part(browser.get("/"), "home-not-counted")
    assert "Not counted: 1,234.56 RON" in left_out
    assert "an amount that is not known" in left_out
    assert "1,234.56 RON" in words(browser.get("/accounts"))


def test_dismissing_the_only_thing_known_says_what_is_left(home: Home, browser: Browser) -> None:
    account = home.account(
        home.household(), "Digi", place("Main", balance=ron(500)), checked=NOW - 2 * HOUR
    )
    home.check(account, NOW - HOUR, place("Main"))
    path = stop_page(account, home.location(account, "Main"), "balance")
    asked = words(browser.get(path))
    assert "Nothing is left to count" in asked and "show as unknown" in asked
    assert "will still count" not in asked
    browser.post(path, **stop_form(browser, path))
    totals = part(browser.get("/"), "totals")
    assert "Nothing to pay" not in totals and "Unknown" in totals


def test_the_reason_about_a_dropped_address_leads_to_the_action(
    home: Home, browser: Browser
) -> None:
    account = home.account(
        home.household(), "Digi", place("Gone", OVERDUE), checked=NOW - timedelta(days=3)
    )
    home.check(account, NOW - HOUR, NEW_ID)
    reasons = part_html(browser.get("/"), "reasons").partition("</ul>")[0]
    [line] = [item for item in reasons.split("<li>") if "no longer reported" in item]
    assert 'href="/accounts"' in line
    assert reasons.count("href=") == 1


@pytest.mark.parametrize("kept", [True, False])
def test_the_reason_about_a_high_balance_leads_to_the_action_if_there_is_one(
    home: Home, browser: Browser, kept: bool
) -> None:
    given = place("Main", OVERDUE, balance=ron(50000))
    account = home.account(home.household(), "Digi", given, checked=NOW - 2 * HOUR)
    home.check(account, NOW - HOUR, place("Main", OVERDUE) if kept else given)
    reasons = part_html(browser.get("/"), "reasons").partition("</ul>")[0]
    [line] = [item for item in reasons.split("<li>") if "higher than the known bills" in item]
    # Only a balance that the latest report left out can be dropped.
    assert ('href="/accounts"' in line) is kept


@pytest.mark.parametrize(
    ("language", "said"),
    [
        ("en", ("complete check that no longer found it", "try again after the next one")),
        ("ro", ("verificare completă care nu a mai găsit-o", "după următoarea")),
    ],
)
def test_a_refusal_to_stop_counting_says_when_it_is_possible(
    home: Home, browser: Browser, language: str, said: tuple[str, str]
) -> None:
    account, _ = gone(home)
    refused = browser.get(stop_page(account, home.location(account, "Flat")))
    text = part(browser.get(f"{refused.headers['location']}&lang={language}"), "notice")
    assert all(item in text for item in said), text


@pytest.mark.parametrize(
    "outcomes",
    [(RunOutcome.INTERRUPTED,), (RunOutcome.RUNNING,), (RunOutcome.INTERRUPTED, RunOutcome.FAILED)],
    ids=["interrupted", "running", "interrupted, then failed"],
)
@pytest.mark.parametrize(
    ("language", "said"),
    [
        ("en", "A recent check was interrupted or is still running, so this address cannot be"),
        ("ro", "O verificare recentă a fost întreruptă sau este încă în curs, așa că adresa"),
    ],
)
def test_the_accounts_page_says_why_an_address_cannot_be_left_out_yet(
    home: Home, browser: Browser, outcomes: tuple[RunOutcome, ...], language: str, said: str
) -> None:
    account, location = gone(home)
    assert said not in words(browser.get(f"/accounts?lang={language}"))
    for outcome in outcomes:
        run = home.repo.start_run(account, NOW)
        if outcome is not RunOutcome.RUNNING:
            home.repo.finish_run(run, outcome, None, 0, NOW)
    page = browser.get(f"/accounts?lang={language}")
    assert words(page).count(said) == 1  # for the address that was not found only
    assert stop_page(account, location) not in page.text
    home.check(account, NOW, NEW_ID)
    page = browser.get(f"/accounts?lang={language}")
    assert said not in words(page) and stop_page(account, location) in page.text


def test_the_romanian_confirmation_says_the_address_will_be_unknown(
    home: Home, browser: Browser
) -> None:
    account = home.account(
        home.household(), "Digi", place("Main", balance=ron(500)), checked=NOW - 2 * HOUR
    )
    home.check(account, NOW - HOUR, place("Main"))
    path = stop_page(account, home.location(account, "Main"), "balance")
    asked = words(browser.get(f"{path}?lang=ro"))
    assert "Situația ei va apărea apoi ca necunoscută, nu ca plătită." in asked


# A check that did not read everything


SHORT_EN = "could not read everything, so something may be missing"
SHORT_RO = "nu a putut citi totul, așa că poate lipsi ceva"
IF_IT_LASTS = {
    "en": "If this lasts, compare with the provider's own site or app.",
    "ro": "Dacă situația persistă, comparați cu site-ul sau aplicația furnizorului.",
}


def part_read(home: Home, *facts: LocationFacts, connector: str = "simulated") -> str:
    """An account that owes nothing as far as is known, after a check that missed something."""
    account = home.account(home.household(), "Engie", *facts, connector=connector)
    home.check(account, NOW, *facts, outcome=RunOutcome.PARTIAL)
    return account


@pytest.mark.parametrize(
    ("language", "reason", "forbidden", "badge"),
    [
        ("en", SHORT_EN, ("Nothing to pay", "None", "Data complete"), "Data incomplete"),
        ("ro", SHORT_RO, ("Nimic de plată", "Date complete"), "Date incomplete"),
    ],
)
def test_after_a_partial_check_nothing_is_said_to_be_nothing(
    home: Home,
    browser: Browser,
    language: str,
    reason: str,
    forbidden: tuple[str, ...],
    badge: str,
) -> None:
    part_read(home, place("Main", PAID, balance=ron(0)))
    page = browser.get(f"/?lang={language}")
    totals = part(page, "totals")
    assert badge in totals
    for text in forbidden:
        assert text not in totals
    found = part(page, "reasons")
    assert reason in found and IF_IT_LASTS[language] in found


@pytest.mark.parametrize("outcome", [RunOutcome.FAILED, RunOutcome.INTERRUPTED])
def test_the_reason_stays_until_a_check_succeeds(
    home: Home, browser: Browser, outcome: RunOutcome
) -> None:
    facts = place("Main", balance=ron(0))
    account = part_read(home, facts)
    home.check(account, NOW, outcome=outcome)
    assert SHORT_EN in part(browser.get("/"), "reasons")
    home.check(account, NOW, facts)
    page = browser.get("/")
    assert SHORT_EN not in words(page)
    assert "Nothing to pay" in part(page, "totals")


def test_partial_checks_for_two_days_show_both_the_age_and_what_is_missing(
    home: Home, browser: Browser
) -> None:
    facts = place("Main", balance=ron(0))
    account = home.account(home.household(), "Engie", facts, checked=NOW - timedelta(hours=49))
    home.check(account, NOW, facts, outcome=RunOutcome.PARTIAL)
    page = browser.get("/")
    assert "Data incomplete" in part(page, "totals")
    found = part(page, "reasons")
    assert "Engie has old data" in found and SHORT_EN in found


def test_a_partial_account_that_is_switched_off_says_both(home: Home, browser: Browser) -> None:
    part_read(home, place("Main", balance=ron(0)), connector="gone")
    page = browser.get("/")
    found = part(page, "reasons")
    assert "switched off" in found and SHORT_EN in found
    assert "Nothing to pay" not in part(page, "totals")


def test_a_mismatch_beside_a_partial_check_names_no_nothing(home: Home, browser: Browser) -> None:
    part_read(home, place("Main", balance=ron(500)), place("Other", PAID, balance=ron(700)))
    warning = part(browser.get("/"), "mismatch")
    assert "None known" in warning and "None" not in warning.replace("None known", "")


# Health of a session that is kept alive


KEPT = {
    "en": ("Last sign-in or renewal", "if it is off or asleep for too long, you have to sign in"),
    "ro": ("Ultima conectare sau reînnoire", "trebuie să vă conectați din nou"),
}


@pytest.mark.parametrize("language", sorted(KEPT))
def test_health_tells_of_a_kept_session_and_only_of_such(
    site: Site, home: Home, browser: Browser, language: str
) -> None:
    label, warning = KEPT[language]
    connector = site.services.registry.get("simulated_paste")
    home.account(home.household(), "Plain", checked=None, connector="simulated")
    kept = home.account(
        home.household("Parents"), "Kept", checked=None, connector=connector.manifest.id
    )
    site.services.vault.store(kept, "session", {"token": "sim.normal.424242"})
    assert label not in words(browser.get(f"/health?lang={language}"))
    connector.manifest = replace(connector.manifest, keep_alive=timedelta(minutes=30))
    site.wait(hours=1)
    page = browser.get(f"/health?lang={language}")
    assert words(page).count(label) == 1 and words(page).count(warning) == 1
    assert "10:00" in row(page, label)
    assert "424242" not in page.text and "sim." not in page.text


# Services that are missing or connected twice, and why a check stopped

PHONE, TV = "700111111", "700222222"


class Twin:
    """A provider with one sign-in for each billing account of a login."""

    manifest = Manifest(
        id="twin",
        name="Twin",
        hosts=frozenset({"twin.invalid"}),
        fields=(),
        interactive_login=True,
        keep_alive=timedelta(minutes=30),
        unique_locations=True,
    )

    async def login(self, ctx: Context, credentials: Credentials) -> Challenge:
        return Challenge("paste", "connector.vodafone.paste_tokens")

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session:
        raise AssertionError("not used")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        if session.get("refused"):
            raise SessionExpired
        return session

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        if session.get("down"):
            raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")
        number, others = session["number"], tuple(session["others"])
        location = LocationFacts(number, f"…{number[-4:]}", (THIS_MONTH,))
        found = () if session.get("empty") else (location,)
        return Snapshot(found, complete=bool(found), service=number, other_accounts=others)


class Twins(Home):
    def __init__(self, site: Site) -> None:
        super().__init__(site)
        site.services.registry._connectors["twin"] = Twin()

    def connect(self, household: str, label: str) -> str:
        return self.account(
            household, label, checked=None, state=AccountState.NEW, connector="twin"
        )

    def signed_in(self, account: str, number: str, *others: str, empty: bool = False) -> RunOutcome:
        """A sign-in for one service, and its first check."""
        self.site.services.vault.store_sign_in(
            account, {}, {"number": number, "others": list(others), "empty": empty}
        )
        outcome: RunOutcome = self.site.run(self.site.services.runner.check(account))
        return outcome


@pytest.fixture
def twins(site: Site) -> Twins:
    return Twins(site)


def stop_texts(browser: Browser, account: str, language: str = "en") -> tuple[str, str]:
    """What the health page and the sign-in page say about an account."""
    cards = browser.get(f"/health?lang={language}").text.split('<section class="card">')[1:]
    # The one with the account's link, or else the only one.
    linked = [card for card in cards if f"/accounts/{account}/signin" in card]
    (card,) = linked or cards
    found = re.search(rf"(?s)<dt>{PROBLEM[language]}</dt>\s*<dd>(.*?)</dd>", card)
    assert found is not None
    health = words(found[1])
    page = browser.get(f"/accounts/{account}/signin?lang={language}")
    return health, part(page, "stopped") if 'id="stopped"' in page.text else ""


PROBLEM = {"en": "Problem", "ro": "Problemă"}


def test_a_service_connected_twice_names_the_other_account(twins: Twins, browser: Browser) -> None:
    home = twins.household()
    first, second = twins.connect(home, HOSTILE), twins.connect(home, "Second")
    assert twins.signed_in(first, PHONE) is RunOutcome.OK
    totals = part(browser.get("/"), "totals")
    assert twins.signed_in(second, PHONE) is RunOutcome.FAILED
    wanted = f"already connected as {clean(HOSTILE)}, so its bills were not stored here."
    for text in stop_texts(browser, second):
        assert "The provider needs you to sign in." in text and wanted in text
    for path in ("/health", f"/accounts/{second}/signin"):
        page = browser.get(path).text
        assert "<script>alert" not in page and "&lt;script&gt;" in page, path
        assert PHONE not in page, path
    assert "Acest serviciu este deja conectat ca" in stop_texts(browser, second, "ro")[0]
    after = part(browser.get("/?lang=en"), "totals")
    assert re.findall(r"[\d.,]+ RON", after) == re.findall(r"[\d.,]+ RON", totals)
    # The other account is gone: the text is still right.
    twins.repo.delete_account(first)
    for text in stop_texts(browser, second):
        assert "has been deleted since" in text and "alert" not in text


@pytest.mark.parametrize("elsewhere", [False, True])
def test_another_service_than_the_first_is_named(
    twins: Twins, browser: Browser, elsewhere: bool
) -> None:
    home = twins.household()
    phone = twins.connect(home, "Phone")
    twins.signed_in(phone, PHONE)
    if elsewhere:
        twins.signed_in(twins.connect(home, "Television"), TV)
    assert twins.signed_in(phone, TV) is RunOutcome.FAILED
    wanted = "This account is for the service ending in 1111, but another one was selected"
    end = "already connected as Television." if elsewhere else "add another account for the new"
    for text in stop_texts(browser, phone):
        assert wanted in text and end in text
    assert "serviciul care se termină în 1111" in stop_texts(browser, phone, "ro")[1]
    assert "1,234.56 RON" in words(browser.get("/?lang=en"))
    assert twins.signed_in(phone, PHONE) is RunOutcome.OK
    assert 'id="stopped"' not in browser.get(f"/accounts/{phone}/signin").text
    assert "another one was selected" not in words(browser.get("/health"))


def test_a_service_that_is_not_connected_is_said_once(twins: Twins, browser: Browser) -> None:
    home, parents = twins.household(), twins.household("Parents")
    twins.signed_in(twins.connect(home, "Phone"), PHONE, TV)
    twins.signed_in(twins.connect(parents, "Fixed"), "700444444", TV)
    twins.signed_in(twins.connect(twins.household("Empty"), "Other"), "700555555")
    sentence = (
        "A Twin service ending in 2222 is not connected, or has not been read yet, "
        "so its bills are not included."
    )
    romanian = "Un serviciu Twin care se termină în 2222 nu este conectat"
    for path in ("/", "/?household=home", "/health"):
        page = browser.get(path)
        assert words(page).count(sentence) == 1, path
        assert TV not in page.text
        assert romanian in words(browser.get(path + ("&" if "?" in path else "?") + "lang=ro"))
        browser.get("/?lang=en")
    assert sentence not in words(browser.get("/?household=empty"))
    assert {a.state for a in twins.repo.list_accounts()} == {AccountState.OK}
    assert "complete" in part(browser.get("/"), "totals").lower()
    twins.signed_in(twins.connect(home, "Television"), TV, PHONE)
    for path in ("/", "/health"):
        assert "is not connected" not in words(browser.get(path))


def test_a_service_that_was_never_read_is_not_called_unconnected(
    twins: Twins, browser: Browser
) -> None:
    home = twins.household()
    twins.signed_in(twins.connect(home, "Phone"), PHONE, TV)
    television = twins.connect(home, "Television")
    twins.site.services.vault.store(television, "session", {"down": True})
    twins.site.run(twins.site.services.runner.check(television))
    assert "ending in 2222 is not connected, or has not been read yet" in words(browser.get("/"))


def test_a_refused_renewal_says_the_likely_reasons(
    site: Site, twins: Twins, browser: Browser
) -> None:
    phone = twins.connect(twins.household(), "Phone")
    twins.signed_in(phone, PHONE)
    site.services.vault.store(phone, "session", {"refused": True})
    site.run(site.services.runner.keep_alive(phone))
    for text in stop_texts(browser, phone):
        assert "a browser that was still signed in" in text and "asleep" in text
    assert "un browser rămas conectat" in stop_texts(browser, phone, "ro")[0]


def test_other_providers_say_why_beside_the_category(
    site: Site, twins: Twins, browser: Browser
) -> None:
    account = twins.connect(twins.household(), "Phone")
    site.services.vault.store(account, "session", {"down": True})
    site.run(site.services.runner.check(account))
    wanted = "The provider is not available at the moment. It could not be reached."
    assert stop_texts(browser, account) == (wanted, wanted)
    twins.repo.set_meta(f"stopped:{account}", b"{damaged")
    assert stop_texts(browser, account) == (
        "The provider is not available at the moment.",
        "",
    )


WRONG_FROM_THE_START = "connected to the wrong service from the start, delete it and add it again"


def test_another_service_without_bills_is_not_taken_for_this_one(
    twins: Twins, browser: Browser
) -> None:
    phone = twins.connect(twins.household(), "Phone")
    twins.signed_in(phone, PHONE, TV)
    assert twins.signed_in(phone, TV, PHONE, empty=True) is RunOutcome.FAILED
    assert twins.repo.list_accounts()[0].state is AccountState.ACTION_REQUIRED
    for text in stop_texts(browser, phone):
        assert "service ending in 1111" in text and WRONG_FROM_THE_START in text
    assert "de la început" in stop_texts(browser, phone, "ro")[0]
    assert "service ending in 2222 is not connected" in words(browser.get("/?lang=en"))


def test_an_account_for_a_service_without_bills_connects_it(twins: Twins, browser: Browser) -> None:
    home = twins.household()
    twins.signed_in(twins.connect(home, "Phone"), PHONE, TV)
    television = twins.connect(home, "Television")
    assert twins.signed_in(television, TV, PHONE, empty=True) is RunOutcome.PARTIAL
    assert "is not connected" not in words(browser.get("/"))
    second = twins.connect(home, "Second")
    assert twins.signed_in(second, TV, empty=True) is RunOutcome.FAILED
    assert "already connected as Television" in stop_texts(browser, second)[1]
    twins.repo.delete_account(television)
    assert "service ending in 2222 is not connected" in words(browser.get("/"))
    assert twins.signed_in(second, TV, empty=True) is RunOutcome.PARTIAL
    assert "is not connected" not in words(browser.get("/health"))


@pytest.mark.parametrize(
    "junk",
    [
        rb'["\ud800\ud800\ud800\ud800"]',
        rb'"\ud800\ud800"',
        b'[""]',
        b'""',
        b'["abcd"]',
        b"text",
        b"5",
        b"null",
        b"[1]",
        b'{"category": 1, "detail": 2}',
        rb'{"category": "\ud800", "detail": "\ud800", "holder": "\ud800"}',
        rb'{"category": "action_required", "detail": "service_changed", "holder": "\ud800"}',
        rb'{"category": "action_required", "detail": "service_taken", "holder": 7}',
        b"\xff",
    ],
)
def test_damaged_notes_break_no_page(twins: Twins, browser: Browser, junk: bytes) -> None:
    account = twins.connect(twins.household(), "Phone")
    twins.signed_in(account, PHONE, TV)
    for name in ("stopped", "others", "service"):
        twins.repo.set_meta(f"{name}:{account}", junk)
    for path in ("/", "/health", f"/accounts/{account}/signin"):
        assert browser.get(path).status_code == 200, path
    for name in ("others", "service", "stopped"):
        twins.repo.set_meta(f"{name}:no-such-account", b'"1"')
    assert browser.get("/").status_code == 200
