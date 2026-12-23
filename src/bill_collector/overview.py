"""What every output shows, worked out from the stored data.

A total always says how far it can be trusted: ``complete``, ``stale`` (includes old data)
or ``incomplete`` (an account has never been read in full, or an amount is unknown). Status
and totals rules live in :mod:`bill_collector.domain.bills`. Results are plain values with
no formatting or translated text.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum, auto

from bill_collector.domain.bills import (
    Amounts,
    BillStatus,
    Counted,
    DueGroup,
    derive_status,
    location_breakdown,
    today_in_bucharest,
)
from bill_collector.domain.money import Money
from bill_collector.storage.repo import (
    Account,
    AccountState,
    Bill,
    Household,
    Location,
    NotFoundError,
    Records,
    Repo,
)

_STALE_AFTER = timedelta(hours=48)
# A success further ahead than this was recorded by a wrong clock and proves nothing.
_CLOCK_SLACK = timedelta(days=1)


def _add_up(amounts: Iterable[Amounts]) -> Amounts:
    nothing = Amounts({}, {}, {}, unknown_bills=0, mismatch=False, incomplete=False)
    return sum(amounts, nothing)


class Completeness(StrEnum):
    """How far a total can be trusted, best first."""

    COMPLETE = auto()
    STALE = auto()
    INCOMPLETE = auto()


class NextStep(StrEnum):
    """What the owner of an account should do next."""

    NONE = auto()
    SIGN_IN = auto()
    CHECK_CREDENTIALS = auto()
    WAIT = auto()
    FIRST_CHECK = auto()


@dataclass(frozen=True, slots=True)
class BillRow:
    """One bill as shown. ``counted`` is what it adds to the total named by ``group``."""

    bill_id: str
    household_slug: str
    household_name: str
    account_id: str
    account_label: str
    connector: str
    location_id: str
    location_label: str
    status: BillStatus
    total: Money | None
    remaining: Money | None
    issue_date: date | None
    due_date: date | None
    manually_paid: bool
    last_seen: datetime
    counted: Money | None
    group: DueGroup | None


@dataclass(frozen=True, slots=True)
class LocationView:
    """A location and the lines its amounts are the sum of: its bills and its balance.

    ``balance`` is what the provider last reported. ``balance_counted`` is set when it
    stands in for bills, and is then part of ``amounts.outstanding``.
    """

    id: str
    label: str
    amounts: Amounts
    bills: tuple[BillRow, ...]
    balance: Money | None
    balance_at: datetime | None
    balance_counted: Money | None


@dataclass(frozen=True, slots=True)
class AccountView:
    """An account as far as one household is concerned."""

    id: str
    short_id: str
    label: str
    connector: str
    state: AccountState
    completeness: Completeness
    stale: bool
    last_success: datetime | None
    next_step: NextStep
    last_error: str | None
    amounts: Amounts
    locations: tuple[LocationView, ...]


@dataclass(frozen=True, slots=True)
class HouseholdOverview:
    """A household's totals, open bills and accounts.

    ``completeness`` is ``None`` when there is no account to be complete about.
    """

    id: str
    name: str
    slug: str
    amounts: Amounts
    completeness: Completeness | None
    stale_accounts: int
    never_succeeded_accounts: int
    unknown_bills: int
    bills: tuple[BillRow, ...]
    accounts: tuple[AccountView, ...]


@dataclass(frozen=True, slots=True)
class Overview:
    """The totals over the households shown; an account in two of them is counted once."""

    total: Amounts
    completeness: Completeness | None
    stale_accounts: int
    never_succeeded_accounts: int
    unknown_bills: int
    households: tuple[HouseholdOverview, ...]


def build_overview(repo: Repo, now: datetime, household_slug: str | None = None) -> Overview:
    """Totals, open bills and account health, per household.

    ``now`` must be timezone-aware. An unknown slug raises :class:`NotFoundError`.
    """
    today = today_in_bucharest(now)
    records = repo.read_records()
    households = tuple(
        _household(records, household, now, today)
        for household in _selected(records, household_slug)
    )
    accounts = {view.id: view for household in households for view in household.accounts}
    total = _add_up(household.amounts for household in households)
    return Overview(
        total=total,
        completeness=_worst(household.completeness for household in households),
        stale_accounts=sum(view.stale for view in accounts.values()),
        never_succeeded_accounts=sum(view.last_success is None for view in accounts.values()),
        unknown_bills=total.unknown_bills,
        households=households,
    )


def month_view(
    repo: Repo,
    year: int,
    month: int,
    household_slug: str | None,
    *,
    now: datetime | None = None,
) -> list[BillRow]:
    """Every bill of one month, paid or not, by due date and then account.

    A bill belongs to the month it is due; without a due date, to the month it was issued,
    or failing that first seen. ``now`` decides the statuses and defaults to the present.
    """
    first = date(year, month, 1)
    today = today_in_bucharest(now or datetime.now(UTC))
    records = repo.read_records()
    wanted = {household.id: household for household in _selected(records, household_slug)}
    accounts = {account.id: account for account in records.accounts}
    bills = _bills_by_location(records)
    of_month = {bill.id for bill in records.bills if _month_of(bill).replace(day=1) == first}
    rows = [
        row
        for location in records.locations
        if location.effective_household_id in wanted
        for row in _location(
            wanted[location.effective_household_id],
            accounts[location.account_id],
            location,
            bills[location.id],
            today,
        ).bills
        if row.bill_id in of_month
    ]
    return sorted(rows, key=_by_date)


def _bills_by_location(records: Records) -> defaultdict[str, list[Bill]]:
    grouped: defaultdict[str, list[Bill]] = defaultdict(list)
    for bill in records.bills:
        grouped[bill.location_id].append(bill)
    return grouped


def _selected(records: Records, slug: str | None) -> list[Household]:
    if slug is None:
        return records.households
    found = [household for household in records.households if household.slug == slug]
    if not found:
        raise NotFoundError("no such household")
    return found


def _month_of(bill: Bill) -> date:
    return bill.due_date or bill.issue_date or today_in_bucharest(bill.first_seen)


def _by_date(row: BillRow) -> tuple[bool, date, str, str, str, str]:
    return (
        row.due_date is None,
        row.due_date or date.max,
        row.account_label,
        row.account_id,
        row.location_label,
        row.bill_id,
    )


def _by_urgency(row: BillRow) -> tuple[int, date, str, str, str]:
    """Overdue, then no due date, then upcoming, then unknown."""
    if row.status is BillStatus.UNKNOWN:
        rank = 3
    elif row.due_date is None:
        rank = 1
    else:
        rank = 0 if row.status is BillStatus.OVERDUE else 2
    return (rank, row.due_date or date.max, row.account_label, row.location_label, row.bill_id)


def _worst(states: Iterable[Completeness | None]) -> Completeness | None:
    rank = list(Completeness).index
    return max((state for state in states if state is not None), key=rank, default=None)


def _row(
    household: Household,
    account: Account,
    location: Location,
    bill: Bill,
    line: Counted | None,
    today: date,
) -> BillRow:
    manual = bill.manual_paid_at is not None
    return BillRow(
        bill_id=bill.id,
        household_slug=household.slug,
        household_name=household.name,
        account_id=account.id,
        account_label=account.label,
        connector=account.connector,
        location_id=location.id,
        location_label=location.label,
        status=derive_status(bill.facts, today, manually_paid=manual),
        total=bill.total,
        remaining=bill.remaining,
        issue_date=bill.issue_date,
        due_date=bill.due_date,
        manually_paid=manual,
        last_seen=bill.last_seen,
        counted=None if line is None else line.amount,
        group=None if line is None else line.group,
    )


def _location(
    household: Household,
    account: Account,
    location: Location,
    bills: Sequence[Bill],
    today: date,
) -> LocationView:
    """A location with all its bills, paid ones included."""
    breakdown = location_breakdown(
        [(bill.facts, bill.manual_paid_at is not None) for bill in bills], location.balance, today
    )
    return LocationView(
        id=location.id,
        label=location.label,
        amounts=breakdown.amounts,
        bills=tuple(
            _row(household, account, location, bill, line, today)
            for bill, line in zip(bills, breakdown.bills, strict=True)
        ),
        balance=location.balance,
        balance_at=location.balance_at,
        balance_counted=None if breakdown.balance is None else breakdown.balance.amount,
    )


def _open_only(view: LocationView) -> LocationView:
    """Leave out paid bills, which add nothing to any total."""
    still_open = sorted(
        (row for row in view.bills if row.status is not BillStatus.PAID), key=_by_urgency
    )
    return replace(view, bills=tuple(still_open))


def _next_step(account: Account, checked: bool) -> NextStep:
    if account.state is AccountState.NEW:
        return NextStep.NONE if checked else NextStep.FIRST_CHECK
    return {
        AccountState.ACTION_REQUIRED: NextStep.SIGN_IN,
        AccountState.INVALID_CREDENTIALS: NextStep.CHECK_CREDENTIALS,
        AccountState.FAILING: NextStep.WAIT,
    }.get(account.state, NextStep.NONE)


def _is_stale(last_success: datetime | None, now: datetime) -> bool:
    if last_success is None:
        return False
    age = now - last_success
    return age > _STALE_AFTER or age < -_CLOCK_SLACK


def _account(
    records: Records,
    account: Account,
    locations: tuple[LocationView, ...],
    now: datetime,
) -> AccountView:
    last_success = records.last_success.get(account.id)
    stale = _is_stale(last_success, now)
    amounts = _add_up(location.amounts for location in locations)
    if last_success is None or amounts.incomplete:
        completeness = Completeness.INCOMPLETE
    else:
        completeness = Completeness.STALE if stale else Completeness.COMPLETE
    return AccountView(
        id=account.id,
        short_id=account.short_id,
        label=account.label,
        connector=account.connector,
        state=account.state,
        completeness=completeness,
        stale=stale,
        last_success=last_success,
        next_step=_next_step(account, account.id in records.checked),
        last_error=records.last_category.get(account.id),
        amounts=amounts,
        locations=locations,
    )


def _household(
    records: Records, household: Household, now: datetime, today: date
) -> HouseholdOverview:
    bills = _bills_by_location(records)
    locations: dict[str, list[Location]] = defaultdict(list)
    for location in records.locations:
        locations[location.account_id].append(location)
    views = []
    for account in records.accounts:
        here = tuple(
            _open_only(_location(household, account, location, bills[location.id], today))
            for location in locations[account.id]
            if location.effective_household_id == household.id
        )
        # An account with no location yet counts where the account itself belongs.
        if here or (not locations[account.id] and account.household_id == household.id):
            views.append(_account(records, account, here, now))
    amounts = _add_up(view.amounts for view in views)
    rows = [row for view in views for location in view.locations for row in location.bills]
    return HouseholdOverview(
        id=household.id,
        name=household.name,
        slug=household.slug,
        amounts=amounts,
        completeness=_worst(view.completeness for view in views),
        stale_accounts=sum(view.stale for view in views),
        never_succeeded_accounts=sum(view.last_success is None for view in views),
        unknown_bills=amounts.unknown_bills,
        bills=tuple(sorted(rows, key=_by_urgency)),
        accounts=tuple(views),
    )
