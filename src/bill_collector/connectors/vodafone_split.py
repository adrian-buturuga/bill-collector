"""What is left of each Vodafone bill, from the balance of the account. Amounts are in bani.

The balance is counted from the newest bill back. A new bill may or may not be in it yet, and
a bill may be listed before its amount is known, so only what comes out the same either way
is said.
"""

from dataclasses import dataclass
from datetime import date
from itertools import combinations, groupby

from bill_collector.connectors.common import format_changed

# A bill this many days old or younger may not be in the balance yet. One without an amount
# may not be in it for as long as it has none.
_LAG_DAYS = 3
# A service gets about a bill a month. Each new one is one more way to split the balance, so
# far more of them than that are not believed.
_MOST_NEW = 10

type Left = dict[str, int | None]  # per bill; None if it cannot be told


@dataclass(frozen=True, slots=True)
class Owing:
    """What counting the balance needs to know of a bill."""

    key: str
    issued: date
    total: int | None  # None until the provider says it: then it may be any amount from 0 up.


def _split(bills: list[Owing], balance: int, totals: dict[str, int | None]) -> tuple[Left, bool]:
    """A positive balance counted from the newest bill back, each bill taken as its total.

    Also whether that is exact: the balance runs out at the end of a bill, with nothing over.
    A bill with a total of ``None`` is always ``None``. So is what depends on it, and the
    result counts as exact if the balance reaches such a bill, as some amount would make it so.
    """
    found: Left = {}
    exact, open_ended = True, False
    newest_first = sorted(bills, key=lambda bill: bill.issued, reverse=True)
    for _, group in groupby(newest_first, key=lambda bill: bill.issued):
        day = {bill.key: totals[bill.key] for bill in group}
        # An amount that is not known is counted as 0, which leaves the most for the rest.
        owed = [total for total in day.values() if total is not None and total > 0]
        # Which of several bills of one day is the newest is not known.
        unsure = len(owed) > 1 and 0 < balance < sum(owed)
        open_ended = open_ended or (None in day.values() and balance > 0)
        for key, total in day.items():
            if total is None or (unsure and total > 0):
                found[key] = None
                continue
            # A credit note is already part of the balance, so it takes and adds nothing.
            part = min(total, balance)
            found[key] = part
            exact = exact and part in (total, 0)
            balance -= max(part, 0)
            # Any of these could get less, down to nothing, after a larger unknown amount.
            if open_ended and total > 0 and part != 0:
                found[key] = None
        if unsure:
            balance, exact = 0, False
    return found, open_ended or (exact and balance == 0)


def _missing(bills: list[Owing], new: set[str]) -> set[frozenset[str]]:
    """Which bills the balance may not include yet: the newest one, the newest two and so on.

    Of the bills of one day any may be the newer, so every choice among them is taken. With no
    more than ``_MOST_NEW`` bills, that is about a thousand choices at the very most.
    """
    found: set[frozenset[str]] = set()
    newer: set[str] = set()
    newest_first = sorted(
        (bill for bill in bills if bill.key in new), key=lambda bill: bill.issued, reverse=True
    )
    for _, group in groupby(newest_first, key=lambda bill: bill.issued):
        day = [bill.key for bill in group]
        found |= {
            frozenset(newer.union(chosen))
            for count in range(1, len(day) + 1)
            for chosen in combinations(day, count)
        }
        newer.update(day)
    return found


def remaining(bills: list[Owing], balance: int, today: date) -> tuple[Left, bool]:
    """What is left of each bill.

    Also whether the balance may be older than a bill, so that it must not be reported. A new
    bill is counted with and without, and only what comes out the same is known. A balance
    that no leaving out can explain has them all.
    """
    unsaid = {bill.key for bill in bills if bill.total is None}
    new = unsaid | {bill.key for bill in bills if (today - bill.issued).days <= _LAG_DAYS}
    if len(new) > _MOST_NEW:
        raise format_changed("bad_response")
    if balance <= 0:
        return {bill.key: None if bill.key in new else 0 for bill in bills}, bool(new)
    totals = {bill.key: bill.total for bill in bills}
    # More than all the bills: each is owed in full, and the balance says that there is more.
    if not unsaid and balance > sum(max(bill.total or 0, 0) for bill in bills):
        return dict(totals), False
    whole, exact = _split(bills, balance, totals)
    # A sum with a credit note in it may be any amount.
    credit = any(total is not None and total < 0 for total in totals.values())

    others: list[Left] = []
    explaining: list[frozenset[str]] = []  # the bills without which the balance can be explained
    for left_out in _missing(bills, new):
        found, exact_without = _split(bills, balance, totals | dict.fromkeys(left_out, 0))
        others.append(found)
        # With two bills of one day, which of them a balance holds cannot be told.
        unsure = any(found[key] is None for key in totals.keys() - unsaid)
        if exact_without or unsure or (credit and unsaid & left_out):
            explaining.append(left_out)

    # The usual case: the balance is the newest bills, and could not be any without them. A
    # bill without an amount cannot show in the first half, so it needs only the second.
    if not explaining and exact:
        return whole, False
    # A bill without an amount stays unknown whatever a split without it says.
    differ = {key for key in totals.keys() - unsaid for other in others if other[key] != whole[key]}
    left = {key: None if key in differ else value for key, value in whole.items()}
    return left, bool(differ) or any(unsaid & left_out for left_out in explaining)
