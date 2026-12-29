from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from bill_collector.domain.bills import (
    Amounts,
    BillFacts,
    BillStatus,
    derive_status,
    location_breakdown,
    today_in_bucharest,
)
from bill_collector.domain.money import Money

PAID, OVERDUE, PARTIAL, UNPAID, UNKNOWN = (
    BillStatus.PAID,
    BillStatus.OVERDUE,
    BillStatus.PARTIAL,
    BillStatus.UNPAID,
    BillStatus.UNKNOWN,
)
T = date(2026, 12, 23)


def bill(
    remaining: int | None,
    due: date | None,
    total: int | None = 10000,
    *,
    currency: str = "RON",
    explicitly_paid: bool = False,
) -> BillFacts:
    return BillFacts(
        provider_bill_id="id",
        number=None,
        issue_date=None,
        due_date=due,
        total=None if total is None else Money(total, currency),
        remaining=None if remaining is None else Money(remaining, currency),
        explicitly_paid=explicitly_paid,
    )


def amounts_of(bills: list[tuple[BillFacts, bool]], balance: Money | None, today: date) -> Amounts:
    """The totals the application takes from the breakdown of a location."""
    return location_breakdown(bills, balance, today).amounts


@pytest.mark.parametrize(
    "facts,expected",
    [
        (bill(0, date(2026, 12, 1)), PAID),
        (bill(None, None, explicitly_paid=True), PAID),
        (bill(-500, date(2026, 12, 1)), PAID),  # credit
        (bill(10000, date(2026, 12, 22)), OVERDUE),
        (bill(10000, T), UNPAID),  # due today
        (bill(4000, date(2026, 12, 30)), PARTIAL),
        (bill(4000, date(2026, 12, 22)), OVERDUE),
        (bill(4000, None), PARTIAL),
        (bill(10000, None), UNPAID),
        (bill(12000, T), UNPAID),  # more than the total, e.g. with a penalty
        (bill(4000, T, total=None), UNPAID),
        (bill(None, date(2026, 12, 1)), UNKNOWN),
        (bill(10000, date(2026, 12, 1), explicitly_paid=True), OVERDUE),  # never hide a debt
        (bill(10000, T, explicitly_paid=True), UNPAID),
    ],
)
def test_status(facts: BillFacts, expected: BillStatus) -> None:
    assert derive_status(facts, T) is expected


def test_total_in_another_currency_does_not_make_a_bill_partial() -> None:
    facts = BillFacts("id", None, None, T, Money(10000, "EUR"), Money(4000, "RON"))
    assert derive_status(facts, T) is UNPAID


@pytest.mark.parametrize("remaining", [10000, None])
def test_manually_paid_status(remaining: int | None) -> None:
    facts = bill(remaining, date(2026, 12, 1))
    assert derive_status(facts, T, manually_paid=True) is PAID


def test_today_uses_bucharest() -> None:
    assert today_in_bucharest(datetime(2026, 12, 22, 22, 30, tzinfo=UTC)) == T


@pytest.mark.parametrize(
    "now,expected",
    [
        (datetime(2026, 12, 22, 21, 59, tzinfo=UTC), date(2026, 12, 22)),
        (datetime(2026, 12, 22, 22, 0, tzinfo=UTC), T),
        (datetime(2026, 6, 14, 21, 0, tzinfo=UTC), date(2026, 6, 15)),  # summer time
        (datetime(2026, 12, 23, 3, 0, tzinfo=timezone(timedelta(hours=10))), date(2026, 12, 22)),
    ],
)
def test_today_boundaries(now: datetime, expected: date) -> None:
    assert today_in_bucharest(now) == expected


def test_today_rejects_naive_time() -> None:
    with pytest.raises(ValueError):
        today_in_bucharest(datetime(2026, 12, 23, 12, tzinfo=UTC).replace(tzinfo=None))


def test_bill_due_today_is_not_overdue_just_after_midnight() -> None:
    today = today_in_bucharest(datetime(2026, 12, 22, 22, 1, tzinfo=UTC))
    facts = bill(10000, T)
    assert derive_status(facts, today) is UNPAID
    assert amounts_of([(facts, False)], None, today).this_month == {"RON": 10000}


def test_groups_do_not_overlap() -> None:
    a = amounts_of(
        [
            (bill(8900, date(2026, 12, 15)), False),
            (bill(41230, date(2026, 12, 30)), False),
            (bill(7000, date(2027, 1, 10)), False),
        ],
        None,
        T,
    )
    assert (a.outstanding, a.this_month, a.upcoming) == (
        {"RON": 8900},
        {"RON": 41230},
        {"RON": 7000},
    )
    assert a.due_now == {"RON": 50130}


@pytest.mark.parametrize(
    "due,group",
    [
        (date(2026, 12, 22), "outstanding"),
        (T, "this_month"),
        (date(2026, 12, 31), "this_month"),
        (date(2027, 1, 1), "upcoming"),
        (date(2027, 12, 25), "upcoming"),  # same month number, a year later
        (date(2025, 12, 31), "outstanding"),
        (None, "outstanding"),
    ],
)
def test_group_boundaries(due: date | None, group: str) -> None:
    a = amounts_of([(bill(100, due), False)], None, T)
    groups = {"outstanding": a.outstanding, "this_month": a.this_month, "upcoming": a.upcoming}
    assert {name: value for name, value in groups.items() if value} == {group: {"RON": 100}}


def test_no_due_date_is_outstanding() -> None:
    assert amounts_of([(bill(100, None), False)], None, T).outstanding == {"RON": 100}


@pytest.mark.parametrize("other", [bill(0, T), bill(-9000, date(2026, 12, 1))])
def test_paid_and_overpaid_bills_do_not_reduce_other_amounts(other: BillFacts) -> None:
    a = amounts_of([(bill(100, T), False), (other, False)], None, T)
    assert a == Amounts({}, {"RON": 100}, {}, unknown_bills=0, mismatch=False, incomplete=False)


def test_unknown_uses_balance_instead_of_bills() -> None:
    a = amounts_of([(bill(None, None), False), (bill(100, T), False)], Money(900, "RON"), T)
    assert a.due_now == {"RON": 900} and a.unknown_bills == 1 and not a.incomplete
    assert a.outstanding == {"RON": 900} and a.this_month == {} and not a.mismatch


def test_a_balance_does_not_cover_a_bill_of_unknown_total() -> None:
    bills = [(bill(None, T, total=None), False), (bill(None, T), False)]
    a = amounts_of(bills, Money(900, "RON"), T)
    # Counted once, but nothing shows that the bill without a total is part of it.
    assert a.due_now == {"RON": 900} and a.unknown_bills == 2 and a.incomplete


def test_balance_replaces_upcoming_bills_too() -> None:
    bills = [(bill(None, None), False), (bill(100, date(2027, 1, 5)), False)]
    a = amounts_of(bills, Money(900, "RON"), T)
    assert a.upcoming == {}


def test_balance_does_not_hide_bills_in_another_currency() -> None:
    bills = [(bill(None, None, total=None), False), (bill(100, T, currency="EUR"), False)]
    a = amounts_of(bills, Money(900, "RON"), T)
    assert a.due_now == {"RON": 900, "EUR": 100}


def test_balance_does_not_cover_an_unknown_bill_in_another_currency() -> None:
    a = amounts_of([(bill(None, T, currency="EUR"), False)], Money(900, "RON"), T)
    assert a.due_now == {"RON": 900} and a.incomplete


@pytest.mark.parametrize("balance", [0, -500])
def test_zero_balance_settles_unknown_bills(balance: int) -> None:
    a = amounts_of([(bill(None, None), False)], Money(balance, "RON"), T)
    assert a.due_now == {} and a.unknown_bills == 1 and not a.incomplete


def test_unknown_without_balance_is_incomplete() -> None:
    assert amounts_of([(bill(None, None), False)], None, T).incomplete


def test_unknown_without_balance_keeps_known_amounts() -> None:
    a = amounts_of([(bill(None, None), False), (bill(100, T), False)], None, T)
    assert a.due_now == {"RON": 100} and a.incomplete and a.unknown_bills == 1


def test_balance_alone_is_outstanding() -> None:
    a = amounts_of([], Money(900, "RON"), T)
    assert a == Amounts({"RON": 900}, {}, {}, unknown_bills=0, mismatch=False, incomplete=False)


def test_known_bills_win_over_different_balance() -> None:
    a = amounts_of([(bill(100, T), False)], Money(900, "RON"), T)
    assert a.due_now == {"RON": 100} and a.mismatch


def test_paid_bills_with_positive_balance_are_a_mismatch() -> None:
    a = amounts_of([(bill(0, T), False)], Money(900, "RON"), T)
    assert a.due_now == {} and a.mismatch


@pytest.mark.parametrize(
    "remaining,balance",
    [
        ([100, 200], 300),  # balance covers all groups, upcoming included
        ([0], -500),
        ([-500], 0),
        ([300, -100], 300),
    ],
)
def test_agreeing_balance_is_not_a_mismatch(remaining: list[int], balance: int) -> None:
    dues = [T, date(2027, 1, 5)]
    bills = [(bill(amount, due), False) for amount, due in zip(remaining, dues, strict=False)]
    assert not amounts_of(bills, Money(balance, "RON"), T).mismatch


def test_mismatch_compares_only_the_balance_currency() -> None:
    bills = [(bill(100, T), False), (bill(50, T, currency="EUR"), False)]
    assert not amounts_of(bills, Money(100, "RON"), T).mismatch


def test_no_mismatch_when_a_bill_is_manually_paid() -> None:
    bills = [(bill(100, T), True), (bill(200, T), False)]
    a = amounts_of(bills, Money(300, "RON"), T)
    assert a.due_now == {"RON": 200} and not a.mismatch


def test_negative_balance_counts_as_zero() -> None:
    assert amounts_of([], Money(-500, "RON"), T).due_now == {}


def test_manual_paid_is_excluded() -> None:
    assert amounts_of([(bill(100, T), True)], None, T).due_now == {}


def test_manually_paid_unknown_bill_is_not_unknown() -> None:
    bills = [(bill(None, None), True), (bill(100, T), False)]
    a = amounts_of(bills, Money(900, "RON"), T)
    assert a.due_now == {"RON": 100} and a.unknown_bills == 0 and not a.incomplete


def test_add_sums_per_currency_and_combines_flags() -> None:
    left = Amounts({"RON": 1}, {"RON": 2}, {}, unknown_bills=1, mismatch=True, incomplete=False)
    right = Amounts(
        {"RON": 10, "EUR": 5}, {}, {"EUR": 7}, unknown_bills=2, mismatch=False, incomplete=True
    )
    total = left + right
    assert total == Amounts(
        {"RON": 11, "EUR": 5},
        {"RON": 2},
        {"EUR": 7},
        unknown_bills=3,
        mismatch=True,
        incomplete=True,
    )
    assert total.due_now == {"RON": 13, "EUR": 5}
    assert left.outstanding == {"RON": 1}


currencies = st.sampled_from(["RON", "EUR"])
amounts = st.integers(-(10**9), 10**9)
dues = st.none() | st.dates(date(2026, 10, 1), date(2027, 3, 1))


@st.composite
def bills_with_flags(draw: st.DrawFn, *, known: bool = False) -> tuple[BillFacts, bool]:
    remaining = draw(amounts if known else st.none() | amounts)
    facts = bill(
        remaining, draw(dues), currency=draw(currencies), explicitly_paid=draw(st.booleans())
    )
    return facts, draw(st.booleans())


balances = st.none() | st.builds(Money, amounts, currencies)


@given(st.lists(bills_with_flags(), max_size=8), balances)
def test_due_now_is_never_negative(
    bills: list[tuple[BillFacts, bool]], balance: Money | None
) -> None:
    a = amounts_of(bills, balance, T)
    for group in (a.outstanding, a.this_month, a.upcoming, a.due_now):
        assert all(value > 0 for value in group.values())


@given(st.lists(bills_with_flags(known=True), max_size=8))
def test_groups_sum_to_positive_remaining(bills: list[tuple[BillFacts, bool]]) -> None:
    a = amounts_of(bills, None, T)
    for currency in ("RON", "EUR"):
        expected = sum(
            facts.remaining.minor
            for facts, manual in bills
            if not manual
            and facts.remaining is not None
            and facts.remaining.currency == currency
            and facts.remaining.minor > 0
        )
        groups = (a.outstanding, a.this_month, a.upcoming)
        assert sum(group.get(currency, 0) for group in groups) == expected


@given(st.lists(bills_with_flags(known=True), max_size=8))
def test_currencies_never_mix(bills: list[tuple[BillFacts, bool]]) -> None:
    mixed = amounts_of(bills, None, T)
    split = amounts_of([], None, T)
    for currency in ("RON", "EUR"):
        only = [
            (facts, manual)
            for facts, manual in bills
            if facts.remaining is not None and facts.remaining.currency == currency
        ]
        split += amounts_of(only, None, T)
    assert mixed == split


@pytest.mark.parametrize("balance", [-500, 0, 100, 49999])
@pytest.mark.parametrize("manual_other", [False, True])
def test_balance_below_known_debt_does_not_replace_it(balance: int, manual_other: bool) -> None:
    bills = [(bill(None, None), False), (bill(50000, date(2026, 12, 1)), False)]
    if manual_other:
        bills.append((bill(700, T), True))
    a = amounts_of(bills, Money(balance, "RON"), T)
    assert a == Amounts({"RON": 50000}, {}, {}, unknown_bills=1, mismatch=True, incomplete=True)


def test_balance_below_known_debt_keeps_the_normal_groups() -> None:
    bills = [
        (bill(None, None), False),
        (bill(100, date(2026, 12, 1)), False),
        (bill(200, T), False),
        (bill(300, date(2027, 1, 5)), False),
    ]
    a = amounts_of(bills, Money(599, "RON"), T)
    assert (a.outstanding, a.this_month, a.upcoming) == ({"RON": 100}, {"RON": 200}, {"RON": 300})
    assert a.mismatch and a.incomplete


def test_balance_equal_to_known_debt_stands_in() -> None:
    bills = [(bill(None, None), False), (bill(100, T), False), (bill(300, date(2027, 1, 5)), False)]
    a = amounts_of(bills, Money(400, "RON"), T)
    assert a == Amounts({"RON": 400}, {}, {}, unknown_bills=1, mismatch=False, incomplete=False)


@pytest.mark.parametrize(
    "balance,mismatch",
    [(-500, False), (0, False), (1000, False), (1001, True), (500000, True)],
)
def test_manual_payment_explains_only_its_own_amount(balance: int, mismatch: bool) -> None:
    bills = [(bill(1000, T), True), (bill(0, T), False)]
    assert amounts_of(bills, Money(balance, "RON"), T).mismatch is mismatch


@pytest.mark.parametrize("balance,mismatch", [(199, True), (200, False), (300, False), (301, True)])
def test_balance_range_with_a_manual_payment(balance: int, mismatch: bool) -> None:
    bills = [(bill(100, T), True), (bill(200, T), False)]
    assert amounts_of(bills, Money(balance, "RON"), T).mismatch is mismatch


@pytest.mark.parametrize(
    "balance,mismatch", [(199, True), (200, False), (201, True), (500000, True)]
)
def test_a_marked_bill_without_amount_or_total_explains_nothing(
    balance: int, mismatch: bool
) -> None:
    bills = [(bill(None, None, None), True), (bill(200, T), False)]
    assert amounts_of(bills, Money(balance, "RON"), T).mismatch is mismatch


@pytest.mark.parametrize("manual", [False, True])
def test_balance_beside_a_bill_of_unknown_amount_called_paid_is_flagged(manual: bool) -> None:
    paid = bill(None, None, explicitly_paid=True)
    a = amounts_of([(paid, manual)], Money(50000, "RON"), T)
    assert a.due_now == {} and a.mismatch


@given(st.lists(bills_with_flags(), max_size=8), balances)
@example([(bill(None, None), False), (bill(1, None), False)], Money(0, "RON"))
def test_known_open_debt_is_never_hidden(
    bills: list[tuple[BillFacts, bool]], balance: Money | None
) -> None:
    a = amounts_of(bills, balance, T)
    for currency in ("RON", "EUR"):
        known = sum(
            facts.remaining.minor
            for facts, manual in bills
            if not manual
            and facts.remaining is not None
            and facts.remaining.currency == currency
            and facts.remaining.minor > 0
        )
        assert a.due_now.get(currency, 0) + a.upcoming.get(currency, 0) >= known


def changed(bill_id: str, total: int, *, currency: str = "RON", paid: bool = False) -> BillFacts:
    """A bill whose total changed without the provider saying what is left."""
    return replace(
        bill(None, T, total, currency=currency, explicitly_paid=paid), provider_bill_id=bill_id
    )


@pytest.mark.parametrize("balance,incomplete", [(0, True), (249, True), (250, False), (900, False)])
def test_balance_below_the_new_total_of_a_changed_bill(balance: int, incomplete: bool) -> None:
    bills = [(changed("a", 250), False)]
    a = location_breakdown(bills, Money(balance, "RON"), T, changed_bills={"a"}).amounts
    assert a.outstanding == ({"RON": balance} if balance else {})
    assert a.incomplete is incomplete and not a.mismatch


def test_a_bill_whose_amount_was_never_given_does_not_make_the_balance_outdated() -> None:
    a = location_breakdown([(changed("a", 250), False)], Money(100, "RON"), T).amounts
    assert not a.incomplete


@pytest.mark.parametrize("balance,incomplete", [(599, True), (600, False)])
def test_changed_bills_and_open_amounts_add_up_against_the_balance(
    balance: int, incomplete: bool
) -> None:
    bills = [
        (changed("a", 250), False),
        (changed("b", 300), False),
        (replace(bill(50, T), provider_bill_id="c"), False),
        # Neither marked bills nor other currencies are expected in the balance.
        (changed("d", 1000), True),
        (replace(bill(70, T, currency="EUR"), provider_bill_id="e"), False),
    ]
    a = location_breakdown(bills, Money(balance, "RON"), T, changed_bills={"a", "b", "d"}).amounts
    assert a.incomplete is incomplete


def test_a_marked_changed_bill_does_not_count_against_the_balance() -> None:
    bills = [(changed("a", 250), True), (changed("b", 40), False)]
    a = location_breakdown(bills, Money(40, "RON"), T, changed_bills={"a", "b"}).amounts
    assert not a.incomplete


@pytest.mark.parametrize("balance,mismatch", [(119, False), (120, False), (121, True)])
def test_a_marked_bill_of_unknown_amount_explains_its_total(balance: int, mismatch: bool) -> None:
    breakdown = location_breakdown([(bill(None, T, 120), True)], Money(balance, "RON"), T)
    assert breakdown.amounts.mismatch is mismatch
    assert breakdown.balance_unexplained is mismatch


def test_a_marked_bill_called_paid_explains_nothing() -> None:
    bills = [(bill(None, T, 120, explicitly_paid=True), True)]
    assert amounts_of(bills, Money(120, "RON"), T).mismatch


@pytest.mark.parametrize("balance,used", [(220, False), (221, True)])
def test_a_marked_total_explains_a_balance_above_kept_amounts(balance: int, used: bool) -> None:
    bills = [
        (replace(bill(100, T), provider_bill_id="a"), False),
        (replace(bill(None, T, 120), provider_bill_id="b"), True),
    ]
    breakdown = location_breakdown(bills, Money(balance, "RON"), T, kept_bills={"a"})
    assert (breakdown.balance is not None) is used
    assert not breakdown.amounts.mismatch


def unsaid(bill_id: str, total: int, *, currency: str = "RON") -> BillFacts:
    """A bill whose amount was never given."""
    return replace(bill(None, T, total, currency=currency), provider_bill_id=bill_id)


@pytest.mark.parametrize("balance,incomplete", [(250, True), (399, True), (400, False)])
def test_a_changed_bill_brings_the_other_unknown_totals_into_the_comparison(
    balance: int, incomplete: bool
) -> None:
    bills = [
        (changed("a", 250), False),
        (unsaid("b", 150), False),
        # Neither marked nor paid bills, nor other currencies, are expected in the balance.
        (unsaid("c", 1000), True),
        (replace(bill(None, T, 1000, explicitly_paid=True), provider_bill_id="d"), False),
    ]
    a = location_breakdown(bills, Money(balance, "RON"), T, changed_bills={"a"}).amounts
    assert a.incomplete is incomplete


def test_without_a_changed_bill_unknown_totals_are_not_compared() -> None:
    bills = [(unsaid("a", 250), False), (unsaid("b", 150), False)]
    assert not location_breakdown(bills, Money(100, "RON"), T).amounts.incomplete


def owing(bill_id: str, remaining: int, *, currency: str = "RON") -> BillFacts:
    return replace(bill(remaining, T, currency=currency), provider_bill_id=bill_id)


@pytest.mark.parametrize(
    ("balance", "newer", "mismatch"),
    [
        (0, ("a", "b"), False),
        (-5, ("a", "b"), False),
        # Above 0 it may hold a debt that no bill names.
        (1, ("a", "b"), True),
        (299, ("a", "b"), True),
        # One of the amounts was not given after the balance.
        (0, ("a",), True),
        (0, (), True),
        # A higher balance still says that something may be missing.
        (301, ("a", "b"), True),
    ],
)
def test_a_balance_says_nothing_about_newer_amounts(
    balance: int, newer: tuple[str, ...], mismatch: bool
) -> None:
    bills = [(owing("a", 100), False), (owing("b", 200), False)]
    amounts = location_breakdown(
        bills, Money(balance, "RON"), T, balance_is_kept=True, newer_bills=newer
    )
    assert amounts.amounts.mismatch is mismatch
    assert amounts.balance_used is mismatch
    assert amounts.amounts.due_now == {"RON": 300}


def test_a_new_balance_below_the_amounts_is_a_contradiction() -> None:
    assert amounts_of([(owing("a", 100), False)], Money(0, "RON"), T).mismatch


@pytest.mark.parametrize("marked", [True, False])
def test_an_old_amount_that_is_not_compared_does_not_matter(marked: bool) -> None:
    other = owing("b", 50) if marked else owing("b", 50, currency="EUR")
    bills = [(owing("a", 100), False), (other, marked)]
    breakdown = location_breakdown(
        bills, Money(0, "RON"), T, balance_is_kept=True, newer_bills={"a"}
    )
    assert not breakdown.amounts.mismatch
