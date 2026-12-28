"""What is left of each Vodafone bill, against every unsaid amount and against what is owed."""

from dataclasses import dataclass
from datetime import date, timedelta
from itertools import product

from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from bill_collector.connectors import vodafone
from bill_collector.domain.bills import location_breakdown
from bill_collector.domain.money import Money

TODAY = date(2026, 3, 15)
BILLED = st.lists(
    st.tuples(st.integers(0, 7), st.one_of(st.none(), st.integers(-2, 5))),
    min_size=1,
    max_size=5,
).filter(lambda rows: 1 <= sum(total is None for _, total in rows) <= 2)


def billed(key: str, ago: int, total: int | None, balance: int) -> vodafone._Bill:
    amount = None if total is None else Money(total, "RON")
    day = TODAY - timedelta(days=ago)
    return vodafone._Bill(key, key, day, None, amount, amount, Money(balance, "RON"))


def left_of(bills: list[vodafone._Bill]) -> dict[str, int | None]:
    location = vodafone._location("700111222", bills, TODAY)
    return {
        item.provider_bill_id: None if item.remaining is None else item.remaining.minor
        for item in location.bills
    }


@settings(max_examples=400, deadline=None)
@given(BILLED, st.integers(-2, 12))
@example([(1, None), (1, 1), (40, 2)], 2)
def test_nothing_is_said_that_another_amount_would_change(
    rows: list[tuple[int, int | None]], balance: int
) -> None:
    bills = [billed(str(number), *row, balance) for number, row in enumerate(rows)]
    said = left_of(bills)
    unsaid = [number for number, (_, total) in enumerate(rows) if total is None]
    results = []
    # From nothing to more than the whole balance: beyond that, nothing changes.
    for amounts in product(range(max(balance, 0) + 2), repeat=len(unsaid)):
        filled = list(bills)
        for number, amount in zip(unsaid, amounts, strict=True):
            filled[number] = billed(str(number), rows[number][0], amount, balance)
        results.append(left_of(filled))
    for key, left in said.items():
        assert left is None or {found[key] for found in results} <= {left, None}, key


@dataclass(frozen=True)
class Truth:
    """One bill as it really is."""

    ago: int
    amount: int
    said: bool = True  # Vodafone has said the amount.
    counted: bool = True  # An unsaid amount is already part of the balance.


TRUTHS = st.builds(
    Truth,
    ago=st.sampled_from([0, 1, 3, 4, 30, 31]),
    amount=st.integers(1, 4),
    said=st.sampled_from([True, True, True, False]),
    counted=st.booleans(),
)


@st.composite
def histories(draw: st.DrawFn) -> tuple[list[Truth], int, int, list[int]]:
    """Bills from the oldest, how many of the oldest are paid and of the newest not yet in
    the balance, and the order in which they are listed.

    Paid oldest first and in full. Not covered, as the balance cannot show it: bills paid out
    of order, a credit or part payment beside a balance that lags, and an amount left out of a
    balance that holds a newer bill.
    """
    bills = sorted(draw(st.lists(TRUTHS, min_size=1, max_size=5)), key=lambda b: -b.ago)
    paid = draw(st.integers(0, len(bills)))
    lagging = draw(st.integers(0, len(bills) - paid))
    # Only a bill of the last days, or one without an amount, is late in the balance.
    while lagging and any(b.said and b.ago > 3 for b in bills[len(bills) - lagging :]):
        lagging -= 1
    return bills, paid, lagging, draw(st.permutations(range(len(bills))))


@settings(max_examples=3000, deadline=None)
@given(histories())
# Two older bills of one day, one owed, and a new one not yet in the balance.
@example(([Truth(30, 4), Truth(30, 6), Truth(1, 6)], 1, 1, [1, 0, 2]))
# An unsaid bill that is no longer new, with nothing else to pay.
@example(([Truth(30, 4), Truth(4, 2, said=False, counted=False)], 1, 0, [0, 1]))
def test_what_is_really_owed_is_never_shown_as_paid_or_as_less_without_a_warning(
    history: tuple[list[Truth], int, int, list[int]],
) -> None:
    truths, paid, lagging, order = history
    owing = range(paid, len(truths))
    # An amount left out of the balance while a newer bill is in it cannot be seen: such a
    # bill is taken as paid once nothing of the balance is left for it, and without a warning.
    newer_counted = range(paid, len(truths) - lagging - 1)
    assume(all(truths[n].said or truths[n].counted for n in newer_counted))
    balance = sum(
        truths[n].amount
        for n in owing
        if n < len(truths) - lagging and (truths[n].said or truths[n].counted)
    )
    bills = [
        billed(str(n), truths[n].ago, truths[n].amount if truths[n].said else None, balance)
        for n in order
    ]
    location = vodafone._location("700111222", bills, TODAY)
    breakdown = location_breakdown(
        [(item, False) for item in location.bills], location.balance, TODAY
    )
    for item in location.bills:
        if int(item.provider_bill_id) in owing:
            assert item.remaining is None or item.remaining.minor > 0, item
    amounts = breakdown.amounts
    shown = sum(sum(group.values()) for group in (amounts.due_now, amounts.upcoming))
    if shown < sum(truths[n].amount for n in owing):
        assert amounts.incomplete or breakdown.balance_unexplained
