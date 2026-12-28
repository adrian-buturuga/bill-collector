"""What every output shows, worked out from the stored data.

A total always says how far it can be trusted: ``complete``, ``stale`` (includes old data)
or ``incomplete`` (an account has never been read in full, a check since its last success did
not read everything, or something is unknown or unexplained). Status and totals rules live in
:mod:`bill_collector.domain.bills`. Results are plain values with no formatting or translated
text.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum, auto

from bill_collector.domain.bills import (
    Amounts,
    BillStatus,
    Counted,
    DueGroup,
    LocationBreakdown,
    derive_status,
    location_breakdown,
    today_in_bucharest,
)
from bill_collector.domain.money import Money
from bill_collector.storage.repo import (
    Account,
    AccountState,
    Bill,
    Dismissed,
    Household,
    Location,
    NotFoundError,
    Records,
    Repo,
    RunOutcome,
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


class Dismissal(StrEnum):
    """What came of asking to stop counting something."""

    DONE = auto()
    # It is not something the provider dropped.
    REFUSED = auto()
    # What would stop counting is not what the owner was shown.
    CHANGED = auto()


class NextStep(StrEnum):
    """What the owner of an account should do next."""

    NONE = auto()
    SIGN_IN = auto()
    CHECK_CREDENTIALS = auto()
    WAIT = auto()
    FIRST_CHECK = auto()


@dataclass(frozen=True, slots=True)
class BillRow:
    """One bill as shown. ``counted`` is what it adds to the total named by ``group``.

    ``no_longer_listed`` means the latest report of its location did not include it.
    ``remaining_from`` is set if the bill was reported without its remaining amount since that
    was given, at this time. ``not_counted`` means the owner dismissed its location.
    """

    bill_id: str
    household_slug: str
    household_name: str
    account_id: str
    account_label: str
    connector: str
    location_id: str
    location_label: str = field(repr=False)
    status: BillStatus
    total: Money | None
    remaining: Money | None
    issue_date: date | None
    due_date: date | None
    manually_paid: bool
    last_seen: datetime
    no_longer_listed: bool
    remaining_from: datetime | None
    counted: Money | None
    group: DueGroup | None
    not_counted: bool = False


@dataclass(frozen=True, slots=True)
class LocationView:
    """A location and the lines its amounts are the sum of: its bills and its balance.

    ``balance`` is what the provider last gave, at ``balance_from`` if the latest report left it
    out. ``balance_counted`` is set when it stands in for bills, and is then part of
    ``amounts.outstanding``. ``stale`` means the provider has not reported the location for too
    long, and ``old_since`` that it has left out for too long an amount that the totals depend
    on, last given then. ``nothing_known`` means it never gave a bill or a balance, and
    ``balance_unexplained`` that the balance is higher than the known bills account for.

    ``vanished`` means that a later check which read everything did not report the location,
    and ``held_back`` that it would, were no check after that one running or interrupted.
    If the owner ``dismissed`` it, it adds nothing to any total and nothing about it needs
    attention; a dismissed balance is left out as if the provider had never given one.
    ``left_out`` is then what a dismissed location would add, and ``left_out_unsure`` says that
    there is, or may be, more than that.
    """

    id: str
    label: str = field(repr=False)
    amounts: Amounts
    bills: tuple[BillRow, ...]
    balance: Money | None
    balance_from: datetime | None
    last_reported_at: datetime | None
    stale: bool
    old_since: datetime | None
    nothing_known: bool
    balance_unexplained: bool
    balance_counted: Money | None
    vanished: bool
    dismissed: Dismissed | None
    left_out: dict[str, int] | None = None
    left_out_unsure: bool = False
    held_back: bool = False


@dataclass(frozen=True, slots=True)
class AccountView:
    """An account as far as one household is concerned.

    ``stale`` is about the account's last success; ``completeness`` also covers its stale
    locations, old and unknown amounts. ``partial`` means that a check did not read
    everything and none has succeeded since. No ``locations`` means that none were ever found.
    """

    id: str
    short_id: str
    label: str
    connector: str
    state: AccountState
    completeness: Completeness
    stale: bool
    partial: bool
    last_success: datetime | None
    last_outcome: RunOutcome | None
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
    accounts_not_ok: int
    unknown_bills: int
    bills: tuple[BillRow, ...]
    accounts: tuple[AccountView, ...]


@dataclass(frozen=True, slots=True)
class MissingService:
    """A service of a login that no account has, so its bills are not included.

    ``number`` is the last 4 digits of its billing account.
    """

    connector: str
    number: str


@dataclass(frozen=True, slots=True)
class Overview:
    """The totals over the households shown; an account in two of them is counted once."""

    total: Amounts
    completeness: Completeness | None
    stale_accounts: int
    never_succeeded_accounts: int
    accounts_not_ok: int
    unknown_bills: int
    households: tuple[HouseholdOverview, ...]
    # As told by the accounts shown; it changes no total and no state.
    missing: tuple[MissingService, ...]


def build_overview(repo: Repo, now: datetime, household_slug: str | None = None) -> Overview:
    """Totals, open bills and account health, per household.

    ``now`` must be timezone-aware. An unknown slug raises :class:`NotFoundError`.
    """
    today = today_in_bucharest(now)
    records = repo.read_records()
    grouped = _group_records(records)
    households = tuple(
        _household(records, grouped, household, now, today)
        for household in _selected(records, household_slug)
    )
    accounts = {view.id: view for household in households for view in household.accounts}
    total = _add_up(household.amounts for household in households)
    return Overview(
        total=total,
        completeness=_worst(household.completeness for household in households),
        stale_accounts=sum(view.stale for view in accounts.values()),
        never_succeeded_accounts=sum(view.last_success is None for view in accounts.values()),
        accounts_not_ok=sum(view.state is not AccountState.OK for view in accounts.values()),
        unknown_bills=total.unknown_bills,
        households=households,
        missing=_missing(records, accounts.values()),
    )


def _missing(records: Records, shown: Iterable[AccountView]) -> tuple[MissingService, ...]:
    """What the logins of these accounts have and no account of any household does."""
    connector = {account.id: account.connector for account in records.accounts}
    connected = {
        (connector.get(account_id), number)
        for account_id, numbers in records.bindings.items()
        for number in numbers
    }
    named = {
        (view.connector, number)
        for view in shown
        for number in records.other_accounts.get(view.id, ())
    }
    found = (MissingService(name, number[-4:]) for name, number in sorted(named - connected))
    return tuple(dict.fromkeys(found))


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
    now = now or datetime.now(UTC)
    today = today_in_bucharest(now)
    records = repo.read_records()
    wanted = {household.id: household for household in _selected(records, household_slug)}
    accounts = {account.id: account for account in records.accounts}
    grouped = _group_records(records)
    of_month = {bill.id for bill in records.bills if _month_of(bill).replace(day=1) == first}
    rows = [
        row
        for location in records.locations
        if location.effective_household_id in wanted
        for row in _location(
            wanted[location.effective_household_id],
            accounts[location.account_id],
            location,
            grouped.bills[location.id],
            now,
            today,
            vanished=_vanished(records.full_reports, grouped, location, now),
        ).bills
        if row.bill_id in of_month
    ]
    return sorted(rows, key=_by_date)


def location_view(records: Records, location_id: str, now: datetime) -> LocationView:
    """One location with all its bills. An unknown ID raises :class:`NotFoundError`."""
    location = next((item for item in records.locations if item.id == location_id), None)
    if location is None:
        raise NotFoundError("no such location")
    household = next(h for h in records.households if h.id == location.effective_household_id)
    account = next(a for a in records.accounts if a.id == location.account_id)
    grouped = _group_records(records)
    return _location(
        household,
        account,
        location,
        grouped.bills[location.id],
        now,
        today_in_bucharest(now),
        vanished=_vanished(records.full_reports, grouped, location, now),
    )


def without(records: Records, location_id: str, what: Dismissed) -> Records:
    """The records as they would be after a dismissal."""
    locations = [
        replace(location, dismissed=what) if location.id == location_id else location
        for location in records.locations
    ]
    return replace(records, locations=locations)


def dismissible(view: LocationView, what: Dismissed) -> bool:
    """Whether the owner may stop counting this: only what the provider has dropped."""
    if view.dismissed == "location":
        return False
    if what == "location":
        return view.vanished
    return view.dismissed is None and view.balance_from is not None


def unsure(view: LocationView) -> bool:
    """Whether there is, or may be, more to pay for a location than its amounts say."""
    amounts = view.amounts
    return bool(
        amounts.unknown_bills or amounts.incomplete or amounts.mismatch or view.nothing_known
    )


def counted_amounts(view: LocationView) -> dict[str, int]:
    """Everything a location adds to the totals, whenever it is due."""
    amounts = view.amounts
    return dict(Counter(amounts.due_now) + Counter(amounts.upcoming))


def other_balance(view: LocationView) -> Money | None:
    """The provider's last balance, if it is not what the location counts."""
    balance = view.balance
    if balance is None:
        return None
    same = {balance.currency: balance.minor} if balance.minor > 0 else {}
    return None if counted_amounts(view) == same else balance


def balance_given_at(view: LocationView) -> datetime | None:
    """When the provider gave the last balance, if it ever did."""
    return None if view.balance is None else view.balance_from or view.last_reported_at


def dismissal_mark(view: LocationView, what: Dismissed) -> str:
    """What a form sends along to say what its page showed would stop counting.

    The balance and when it was given are part of it even if the balance does not count.
    """
    balance, at = view.balance, balance_given_at(view)
    given = (
        ""
        if balance is None or at is None
        else f"{balance.minor} {balance.currency} {at.isoformat()}"
    )
    counted = (f"{minor} {currency}" for currency, minor in sorted(counted_amounts(view).items()))
    unknown = f"{view.amounts.unknown_bills} {int(unsure(view))}"
    return ";".join([what, given, *counted, unknown])


def stop_counting(
    repo: Repo, location_id: str, what: Dismissed, shown: str, now: datetime
) -> Dismissal:
    """Dismiss a location or its balance, if it still may be and is what ``shown`` says."""
    result = Dismissal.REFUSED

    def allowed(records: Records) -> bool:
        nonlocal result
        view = location_view(records, location_id, now)
        if view.dismissed == what:
            # A second click: nothing to write, and the first one did what was asked.
            result = Dismissal.DONE
            return False
        if dismissible(view, what):
            same = shown == dismissal_mark(view, what)
            result = Dismissal.DONE if same else Dismissal.CHANGED
        return result is Dismissal.DONE

    repo.set_dismissed(location_id, what, allowed)
    return result


def _vanished(
    reports: dict[str, datetime], grouped: "_Grouped", location: Location, now: datetime
) -> bool:
    """Whether the last check that read everything came later and did not report the location.

    Such a check reports at least one address, so another one must be dated at or after its
    start. Otherwise the clock was set back while it ran, and its times prove nothing.
    """
    checked = reports.get(location.account_id)
    if checked is None or checked > now or location.balance_at is None:
        return False
    return location.balance_at < checked and any(
        other.balance_at is not None and other.balance_at >= checked
        for other in grouped.locations[location.account_id]
    )


@dataclass(frozen=True, slots=True)
class _Grouped:
    """Locations by account and bills by location."""

    locations: defaultdict[str, list[Location]]
    bills: defaultdict[str, list[Bill]]


def _group_records(records: Records) -> _Grouped:
    grouped = _Grouped(defaultdict(list), defaultdict(list))
    for location in records.locations:
        grouped.locations[location.account_id].append(location)
    for bill in records.bills:
        grouped.bills[bill.location_id].append(bill)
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
        no_longer_listed=bill.last_seen != location.balance_at,
        remaining_from=bill.remaining_from,
        counted=None if line is None else line.amount,
        group=None if line is None else line.group,
    )


def _given_after(bill: Bill, moment: datetime | None) -> bool:
    """Whether what is left of a bill was said after this moment."""
    given = bill.remaining_given_at
    return given is not None and moment is not None and given > moment


def _old_since(
    location: Location, bills: Sequence[Bill], breakdown: LocationBreakdown, now: datetime
) -> datetime | None:
    """The oldest time of an amount that was left out for too long and still matters.

    A bill that was settled stays so; only amounts that count can get too old.
    """
    given = [
        bill.remaining_from
        for bill, line in zip(bills, breakdown.bills, strict=True)
        if line is not None
    ]
    if breakdown.balance_used:
        given.append(location.balance_from)
    return min((at for at in given if at is not None and _is_stale(at, now)), default=None)


def _holds_no_debt(location: Location, bills: Sequence[Bill]) -> bool:
    """Whether there is only a balance of 0 or less, which leaves nothing to get old."""
    return not bills and location.balance is not None and location.balance.minor <= 0


def _location(
    household: Household,
    account: Account,
    location: Location,
    bills: Sequence[Bill],
    now: datetime,
    today: date,
    *,
    vanished: bool,
) -> LocationView:
    """A location with all its bills, paid ones included."""
    counted = location
    if location.dismissed == "balance":
        counted = replace(location, balance=None, balance_given_at=None)
    breakdown = location_breakdown(
        [(bill.facts, bill.manual_paid_at is not None) for bill in bills],
        counted.balance,
        today,
        kept_bills={bill.provider_bill_id for bill in bills if bill.remaining_from},
        balance_is_kept=counted.balance_from is not None,
        changed_bills={bill.provider_bill_id for bill in bills if bill.total_changed_at},
        newer_bills={
            bill.provider_bill_id for bill in bills if _given_after(bill, counted.balance_given_at)
        },
    )
    stale = location.balance_at is None or _is_stale(location.balance_at, now)
    view = LocationView(
        id=location.id,
        label=location.label,
        amounts=breakdown.amounts,
        bills=tuple(
            _row(household, account, location, bill, line, today)
            for bill, line in zip(bills, breakdown.bills, strict=True)
        ),
        balance=location.balance,
        balance_from=location.balance_from,
        last_reported_at=location.balance_at,
        stale=stale,
        old_since=None
        if vanished and _holds_no_debt(counted, bills)
        else _old_since(counted, bills, breakdown, now),
        nothing_known=not bills and counted.balance is None,
        balance_unexplained=breakdown.balance_unexplained,
        balance_counted=None if breakdown.balance is None else breakdown.balance.amount,
        vanished=vanished,
        dismissed=location.dismissed,
    )
    return _not_counted(view) if location.dismissed == "location" else view


def _not_counted(view: LocationView) -> LocationView:
    """A dismissed location: still there to see, but nothing to add up or to warn about."""
    return replace(
        view,
        left_out=counted_amounts(view),
        left_out_unsure=unsure(view),
        amounts=_add_up(()),
        bills=tuple(replace(row, counted=None, group=None, not_counted=True) for row in view.bills),
        stale=False,
        old_since=None,
        nothing_known=False,
        balance_unexplained=False,
        balance_counted=None,
    )


def _open_only(view: LocationView) -> LocationView:
    """Leave out paid bills, which add nothing to any total."""
    still_open = sorted(
        (row for row in view.bills if row.status is not BillStatus.PAID), key=_by_urgency
    )
    return replace(view, bills=tuple(still_open))


def _next_step(account: Account, records: Records) -> NextStep:
    if account.state is AccountState.NEW:
        # Only a check that got an answer, or one under way, leaves nothing to do.
        busy = account.id in records.running or account.id in records.last_category
        return NextStep.NONE if busy else NextStep.FIRST_CHECK
    return {
        AccountState.ACTION_REQUIRED: NextStep.SIGN_IN,
        AccountState.INVALID_CREDENTIALS: NextStep.CHECK_CREDENTIALS,
        AccountState.FAILING: NextStep.WAIT,
    }.get(account.state, NextStep.NONE)


def _is_stale(moment: datetime | None, now: datetime) -> bool:
    """Tell whether something last heard of at ``moment`` is old. ``None``: never was."""
    if moment is None:
        return False
    age = now - moment
    return age > _STALE_AFTER or age < -_CLOCK_SLACK


def owes(amounts: Amounts) -> bool:
    """Tell whether anything is, or may be, still to pay."""
    return bool(
        amounts.outstanding or amounts.this_month or amounts.upcoming or amounts.unknown_bills
    )


def _account(
    records: Records,
    account: Account,
    locations: tuple[LocationView, ...],
    now: datetime,
) -> AccountView:
    last_success = records.last_success.get(account.id)
    stale = _is_stale(last_success, now)
    amounts = _add_up(location.amounts for location in locations)
    # A location that owes nothing may be a cancelled contract, which must not warn forever.
    old = stale or any(
        location.old_since or (location.stale and owes(location.amounts)) for location in locations
    )
    # A provider with no address for us is more likely misread than without bills.
    unknown = not locations or any(
        location.nothing_known or location.balance_unexplained for location in locations
    )
    partial = account.id in records.partial
    if last_success is None or partial or amounts.incomplete or unknown:
        completeness = Completeness.INCOMPLETE
    else:
        completeness = Completeness.STALE if old else Completeness.COMPLETE
    return AccountView(
        id=account.id,
        short_id=account.short_id,
        label=account.label,
        connector=account.connector,
        state=account.state,
        completeness=completeness,
        stale=stale,
        partial=partial,
        last_success=last_success,
        last_outcome=records.last_outcome.get(account.id),
        next_step=_next_step(account, records),
        last_error=records.last_category.get(account.id),
        amounts=amounts,
        locations=locations,
    )


def _held_back(records: Records, grouped: _Grouped, location: Location, now: datetime) -> bool:
    """Whether only a check that did not come to an end keeps a location from having vanished."""
    if _vanished(records.full_reports, grouped, location, now):
        return False
    return _vanished(records.held_reports, grouped, location, now)


def _household(
    records: Records, grouped: _Grouped, household: Household, now: datetime, today: date
) -> HouseholdOverview:
    views = []
    for account in records.accounts:
        here = tuple(
            _open_only(
                replace(
                    _location(
                        household,
                        account,
                        location,
                        grouped.bills[location.id],
                        now,
                        today,
                        vanished=_vanished(records.full_reports, grouped, location, now),
                    ),
                    held_back=_held_back(records, grouped, location, now),
                )
            )
            for location in grouped.locations[account.id]
            if location.effective_household_id == household.id
        )
        # An account with no location yet counts where the account itself belongs.
        if here or (not grouped.locations[account.id] and account.household_id == household.id):
            views.append(_account(records, account, here, now))
    amounts = _add_up(view.amounts for view in views)
    rows = [
        row
        for view in views
        for location in view.locations
        for row in location.bills
        if not row.not_counted
    ]
    return HouseholdOverview(
        id=household.id,
        name=household.name,
        slug=household.slug,
        amounts=amounts,
        completeness=_worst(view.completeness for view in views),
        stale_accounts=sum(view.stale for view in views),
        never_succeeded_accounts=sum(view.last_success is None for view in views),
        accounts_not_ok=sum(view.state is not AccountState.OK for view in views),
        unknown_bills=amounts.unknown_bills,
        bills=tuple(sorted(rows, key=_by_urgency)),
        accounts=tuple(views),
    )
