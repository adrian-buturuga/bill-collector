"""Bill facts reported by providers, and the status and totals derived from them."""

from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum, auto
from zoneinfo import ZoneInfo

from bill_collector.domain.money import Money

_BUCHAREST = ZoneInfo("Europe/Bucharest")


class BillStatus(StrEnum):
    """Where a bill stands, as derived by :func:`derive_status`."""

    PAID = auto()
    OVERDUE = auto()
    PARTIAL = auto()
    UNPAID = auto()
    UNKNOWN = auto()


class DueGroup(StrEnum):
    """Which total an amount belongs to; the values name the fields of :class:`Amounts`."""

    OUTSTANDING = auto()
    THIS_MONTH = auto()
    UPCOMING = auto()


@dataclass(frozen=True, slots=True)
class BillFacts:
    """What a provider says about one bill. ``None`` means it did not say."""

    provider_bill_id: str
    number: str | None
    issue_date: date | None
    due_date: date | None
    total: Money | None
    remaining: Money | None
    explicitly_paid: bool = False
    provider_status: str | None = None


@dataclass(frozen=True, slots=True)
class Amounts:
    """Money still to pay, as currency -> minor units. Zero entries are left out."""

    outstanding: dict[str, int]
    this_month: dict[str, int]
    upcoming: dict[str, int]
    unknown_bills: int
    mismatch: bool
    incomplete: bool

    @property
    def due_now(self) -> dict[str, int]:
        """Outstanding plus to pay this month."""
        return _add(self.outstanding, self.this_month)

    def __add__(self, other: "Amounts") -> "Amounts":
        """Combine two totals, keeping currencies apart and any warning flag."""
        return Amounts(
            outstanding=_add(self.outstanding, other.outstanding),
            this_month=_add(self.this_month, other.this_month),
            upcoming=_add(self.upcoming, other.upcoming),
            unknown_bills=self.unknown_bills + other.unknown_bills,
            mismatch=self.mismatch or other.mismatch,
            incomplete=self.incomplete or other.incomplete,
        )


@dataclass(frozen=True, slots=True)
class LocationFacts:
    """A service location with its bills and, if the provider reports one, its balance.

    No balance means that the provider did not say, which is not the same as a balance of 0.
    """

    provider_location_id: str
    label: str
    bills: tuple[BillFacts, ...]
    balance: Money | None = None


@dataclass(frozen=True, slots=True)
class Counted:
    """An amount that is part of a total, and which one."""

    amount: Money
    group: DueGroup


@dataclass(frozen=True, slots=True)
class LocationBreakdown:
    """The totals of a location and the lines they are the sum of.

    ``bills`` is in the order the bills were given; ``None`` means a bill, or the balance,
    adds nothing to the totals. ``balance_used`` tells whether the result depends on the
    balance: it stands in for the bills, even if it is zero, or disagrees with them.
    ``balance_unexplained`` says that it is higher than the bills and the owner's marks explain.
    """

    amounts: Amounts
    bills: tuple[Counted | None, ...]
    balance: Counted | None
    balance_used: bool
    balance_unexplained: bool


def _add(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    # Every value is positive, so Counter's dropping of non-positive results loses nothing.
    return dict(Counter(left) + Counter(right))


def _sum(amounts: Iterable[Money]) -> dict[str, int]:
    """Add up the positive amounts per currency; credits never reduce a debt."""
    totals: Counter[str] = Counter()
    for amount in amounts:
        if amount.minor > 0:
            totals[amount.currency] += amount.minor
    return dict(totals)


def today_in_bucharest(now: datetime) -> date:
    """Return the calendar date in Romania at the given timezone-aware moment."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(_BUCHAREST).date()


def derive_status(bill: BillFacts, today: date, *, manually_paid: bool = False) -> BillStatus:
    """Derive the status of a bill. A known remaining amount outranks a "paid" claim."""
    if manually_paid:
        return BillStatus.PAID
    remaining = bill.remaining
    if remaining is None:
        return BillStatus.PAID if bill.explicitly_paid else BillStatus.UNKNOWN
    if remaining.minor <= 0:
        return BillStatus.PAID
    if bill.due_date is not None and bill.due_date < today:
        return BillStatus.OVERDUE
    total = bill.total
    if total and total.currency == remaining.currency and remaining.minor < total.minor:
        return BillStatus.PARTIAL
    return BillStatus.UNPAID


def _group(due: date | None, today: date) -> DueGroup:
    if due is None or due < today:
        return DueGroup.OUTSTANDING
    if (due.year, due.month) == (today.year, today.month):
        return DueGroup.THIS_MONTH
    return DueGroup.UPCOMING


def _counted(bill: BillFacts, stand_in: Money | None, today: date) -> Counted | None:
    """What an open bill adds to the totals, unless a balance stands in for it."""
    remaining = bill.remaining
    if remaining is None or remaining.minor <= 0:
        return None
    if stand_in is not None and remaining.currency == stand_in.currency:
        return None
    return Counted(remaining, _group(bill.due_date, today))


def _owed(bills: Sequence[BillFacts], currency: str) -> int:
    """Return the positive remaining amounts of these bills in one currency."""
    return _sum(bill.remaining for bill in bills if bill.remaining is not None).get(currency, 0)


def _explained_by_marks(paid: Sequence[BillFacts], currency: str, today: date) -> int:
    """How much of a balance the bills marked as paid by the owner may account for.

    A bill of unknown amount counts as its total, or as nothing if that is unknown too.
    """
    amounts = (
        bill.total if derive_status(bill, today) is BillStatus.UNKNOWN else bill.remaining
        for bill in paid
    )
    return _sum(amount for amount in amounts if amount is not None).get(currency, 0)


def _disagrees(
    balance: Money, open_bills: Sequence[BillFacts], paid: Sequence[BillFacts], today: date
) -> bool:
    """Tell whether the bills and a balance that does not stand in for them conflict.

    A manual payment may or may not have reached the provider yet, so any balance from the
    open debt up to the open debt plus the manually paid amounts is expected.
    """
    floor = max(balance.minor, 0)
    known = _owed(open_bills, balance.currency)
    return floor < known or floor > known + _explained_by_marks(paid, balance.currency, today)


def _says_nothing_of_newer(
    balance: Money, open_bills: Sequence[BillFacts], older: Collection[str]
) -> bool:
    """Tell whether a kept balance is below amounts that are all newer than it.

    ``older`` are the bills whose amounts are not from the latest report.
    """
    owing = (
        bill.provider_bill_id
        for bill in open_bills
        if bill.remaining is not None
        and bill.remaining.currency == balance.currency
        and bill.remaining.minor > 0
    )
    below = max(balance.minor, 0) < _owed(open_bills, balance.currency)
    return below and not any(bill_id in older for bill_id in owing)


def _lags(
    balance: Money,
    open_bills: Sequence[BillFacts],
    unknown: Sequence[BillFacts],
    changed_bills: Collection[str],
) -> bool:
    """Tell whether a balance may not have caught up with a bill whose total changed.

    Once there is such a bill, what is left of none of the unknown bills can be told apart in
    the balance, so it is expected to reach all their totals on top of the known open amounts.
    """
    if not any(bill.provider_bill_id in changed_bills for bill in unknown):
        return False
    totals = _sum(bill.total for bill in unknown if bill.total is not None)
    needed = _owed(open_bills, balance.currency) + totals.get(balance.currency, 0)
    return max(balance.minor, 0) < needed


def _covers(balance: Money, bill: BillFacts) -> bool:
    return bill.total is None or bill.total.currency == balance.currency


def _stand_in(
    bills: Sequence[tuple[BillFacts, bool]],
    balance: Money | None,
    unknown: Sequence[BillFacts],
    kept_bills: Collection[str],
    balance_is_kept: bool,
    today: date,
) -> Money | None:
    """The balance, if it counts instead of the bills."""
    if balance is None:
        return None
    open_bills = [bill for bill, manual in bills if not manual]
    paid = [bill for bill, manual in bills if manual]
    owed, floor = _owed(open_bills, balance.currency), max(balance.minor, 0)
    # A higher balance is newer than the amounts that the latest report left out.
    outdated = (
        not balance_is_kept
        and any(bill.provider_bill_id in kept_bills for bill in open_bills)
        and floor > owed + _explained_by_marks(paid, balance.currency, today)
    )
    wanted = bool(unknown) or not bills or outdated
    return balance if wanted and floor >= owed else None


def location_amounts(
    bills: Sequence[tuple[BillFacts, bool]], balance: Money | None, today: date
) -> Amounts:
    """The totals of :func:`location_breakdown`."""
    return location_breakdown(bills, balance, today).amounts


def location_breakdown(
    bills: Sequence[tuple[BillFacts, bool]],
    balance: Money | None,
    today: date,
    *,
    kept_bills: Collection[str] = (),
    balance_is_kept: bool = False,
    changed_bills: Collection[str] = (),
    unlisted_bills: Collection[str] = (),
) -> LocationBreakdown:
    """Total what one location owes. Each pair is a bill and its manually-paid flag.

    The bills are the source, unless one is unknown or there are none at all; then the
    balance, if there is one, replaces the bills in its currency and counts as outstanding.
    It never replaces a larger known debt.

    ``kept_bills`` are the provider's IDs of the bills whose remaining amount, and
    ``balance_is_kept`` says that the balance, is from an earlier report because the latest one
    left it out. A new balance above such bills replaces them too. A kept balance says nothing
    about bills of unknown amount, so the total is then incomplete. Being lower than the known
    open amounts is no disagreement if the latest report gave all of them: none of their bills
    is in ``kept_bills`` or in ``unlisted_bills``, those that it did not include.

    ``changed_bills`` are the provider's IDs of the bills whose total changed without the
    provider saying what is left. While one of them is open and unknown, a balance below the
    totals of all unknown bills plus the known open amounts stands in, but the total is
    incomplete.

    No bills and no balance give empty, unflagged totals: the caller has to say that nothing
    is known.
    """
    open_bills = [bill for bill, manual in bills if not manual]
    paid = [bill for bill, manual in bills if manual]
    unknown = [bill for bill in open_bills if derive_status(bill, today) is BillStatus.UNKNOWN]
    stand_in = _stand_in(bills, balance, unknown, kept_bills, balance_is_kept, today)
    mismatch = False
    if stand_in is None:
        incomplete = bool(unknown)
        if balance is not None:
            mismatch = _disagrees(balance, open_bills, paid, today) and not (
                balance_is_kept
                and _says_nothing_of_newer(balance, open_bills, {*kept_bills, *unlisted_bills})
            )
    else:
        incomplete = _lags(stand_in, open_bills, unknown, changed_bills) or any(
            balance_is_kept or not _covers(stand_in, bill) for bill in unknown
        )
    lines = tuple(None if manual else _counted(bill, stand_in, today) for bill, manual in bills)
    balance_line = None
    if stand_in is not None and stand_in.minor > 0:
        balance_line = Counted(stand_in, DueGroup.OUTSTANDING)
    every = [line for line in (*lines, balance_line) if line is not None]
    groups = {
        group.value: _sum(line.amount for line in every if line.group is group)
        for group in DueGroup
    }
    amounts = Amounts(
        unknown_bills=len(unknown), mismatch=mismatch, incomplete=incomplete, **groups
    )
    return LocationBreakdown(
        amounts=amounts,
        bills=lines,
        balance=balance_line,
        balance_used=stand_in is not None or mismatch,
        balance_unexplained=mismatch
        and balance is not None
        and balance.minor > _owed(open_bills, balance.currency),
    )
