"""What the pages say about the data: groups, reasons and notices. No amounts are computed."""

from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from bill_collector.connectors.base import ErrorCategory
from bill_collector.domain.bills import Amounts, BillStatus, DueGroup
from bill_collector.overview import (
    AccountView,
    BillRow,
    Completeness,
    HouseholdOverview,
    LocationView,
    NextStep,
    Overview,
    dismissible,
    owes,
)
from bill_collector.runner import PAUSED
from bill_collector.scheduler import REFUSALS
from bill_collector.storage.repo import Account, AccountState, RunOutcome
from bill_collector.web.rendering import Renderer, clean, is_htmx, page_address
from bill_collector.web.translations import Translator

STATUSES = {
    BillStatus.PAID: "status.paid",
    BillStatus.OVERDUE: "status.overdue",
    BillStatus.PARTIAL: "status.partial",
    BillStatus.UNPAID: "status.unpaid",
    BillStatus.UNKNOWN: "status.unknown",
}
COMPLETENESS = {
    Completeness.COMPLETE: "data.complete",
    Completeness.STALE: "data.stale",
    Completeness.INCOMPLETE: "data.incomplete",
}
STATES = {
    AccountState.NEW: "state.new",
    AccountState.OK: "state.ok",
    AccountState.FAILING: "state.failing",
    AccountState.ACTION_REQUIRED: "state.action_required",
    AccountState.INVALID_CREDENTIALS: "state.invalid_credentials",
}
STEPS = {
    NextStep.NONE: "step.none",
    NextStep.SIGN_IN: "step.sign_in",
    NextStep.CHECK_CREDENTIALS: "step.check_credentials",
    NextStep.WAIT: "step.wait",
    NextStep.FIRST_CHECK: "step.first_check",
}
CATEGORIES = {
    ErrorCategory.INVALID_CREDENTIALS: "category.invalid_credentials",
    ErrorCategory.ACTION_REQUIRED: "category.action_required",
    ErrorCategory.RATE_LIMITED: "category.rate_limited",
    ErrorCategory.BLOCKED: "category.blocked",
    ErrorCategory.PROVIDER_UNAVAILABLE: "category.provider_unavailable",
    ErrorCategory.FORMAT_CHANGED: "category.format_changed",
    ErrorCategory.LOGIN_LIMIT: "category.login_limit",
}
# Problems that no category stands for.
_OUTCOMES = {
    RunOutcome.PARTIAL: "health.partial",
    RunOutcome.FAILED: "health.failed",
    RunOutcome.INTERRUPTED: "health.interrupted",
}
_SIGNED_IN_ONLY = "notice.signed_in_only"
# Followed by which account it is about, to offer a check in spite of the refusal.
_CHECK_HELD = "notice.check_held"
# Followed by which account it is about, to say from when it can be checked.
_CHECK_LIMITED = "notice.check_limited"
# What a change led to, by the short name that travels in the address after a redirect.
NOTICES = {
    "account_busy": "notice.account_busy",
    "account_deleted": "notice.account_deleted",
    "check_held": _CHECK_HELD,
    "check_limited": _CHECK_LIMITED,
    "check_not_now": "notice.check_not_now",
    "check_off": "notice.check_off",
    "check_paused": "notice.check_paused",
    "check_started": "notice.check_started",
    "check_too_soon": "notice.check_too_soon",
    "counted_again": "notice.counted_again",
    "dismiss_refused": "notice.dismiss_refused",
    "dismissed": "notice.dismissed",
    "household_added": "notice.household_added",
    "household_deleted": "notice.household_deleted",
    "household_in_use": "notice.household_in_use",
    "location_moved": "notice.location_moved",
    "name_invalid": "notice.name_invalid",
    "paid_changed": "notice.paid_changed",
    "paid_cleared": "notice.paid_cleared",
    "paid_set": "notice.paid_set",
    "signed_in": "notice.signed_in",
    # Followed by which account it is about, to say when that is checked.
    "signed_in_only": _SIGNED_IN_ONLY,
}

# With one every three seconds this outlasts the longest check.
_MOST_POLLS = 120


# Bills in groups


@dataclass(slots=True)
class Group:
    """Lines of one kind. ``balances`` are locations whose balance stands in for bills."""

    key: str
    title: str
    rows: list[BillRow] = field(default_factory=list)
    balances: list[tuple[AccountView, LocationView]] = field(default_factory=list)


def _group_of(row: BillRow, today: date) -> str:
    if row.status is BillStatus.UNKNOWN:
        return "unknown"
    if row.status is BillStatus.OVERDUE:
        return "overdue"
    if row.group is not None:
        return "upcoming" if row.group is DueGroup.UPCOMING else "due"
    # A balance stands in for this one, so it belongs to no total; go by its date.
    due = row.due_date
    later = due is not None and (due.year, due.month) > (today.year, today.month)
    return "upcoming" if later else "due"


def groups(household: HouseholdOverview, today: date) -> list[Group]:
    """The open bills and counted balances of a household, without empty groups."""
    found = {
        "overdue": Group("overdue", "group.overdue"),
        "due": Group("due", "group.due"),
        "upcoming": Group("upcoming", "group.upcoming"),
        "unknown": Group("unknown", "group.unknown"),
    }
    for row in household.bills:
        found[_group_of(row, today)].rows.append(row)
    for account in household.accounts:
        for location in account.locations:
            if location.balance_counted is not None:
                found["due"].balances.append((account, location))
    return [group for group in found.values() if group.rows or group.balances]


def overdue_bills(view: Overview) -> int:
    """How many bills are past their due date."""
    rows = (row for household in view.households for row in household.bills)
    return sum(row.status is BillStatus.OVERDUE for row in rows)


# How far the data can be trusted


@dataclass(frozen=True, slots=True)
class Reason:
    """One reason, and the page where something can be done about it, if there is one."""

    text: str
    link: str | None = None


def _accounts(view: Overview) -> list[AccountView]:
    """Each account once, with its locations in all the households shown."""
    return [account for household in view.households for account in household.accounts]


def _names(accounts: Iterable[AccountView]) -> str:
    return ", ".join(dict.fromkeys(clean(account.label) for account in accounts))


def _found_no_address(account: AccountView) -> bool:
    """Whether the last check got an answer, but neither it nor an earlier one an address."""
    return not account.locations and account.last_outcome in (RunOutcome.OK, RunOutcome.PARTIAL)


def _account_reasons(t: Translator, accounts: Iterable[AccountView]) -> list[str]:
    reasons = []
    for account in {account.id: account for account in accounts}.values():
        label = clean(account.label)
        if _found_no_address(account):
            reasons.append(t("reason.no_addresses", account=label))
        elif account.last_success is None:
            reasons.append(t("reason.never", account=label))
        elif account.stale:
            moment = t.moment(account.last_success)
            reasons.append(t("reason.stale_account", account=label, moment=moment))
        # Besides its age; the reason for no address says as much already.
        if account.partial and not _found_no_address(account):
            reasons.append(t("reason.partial", account=label))
    return reasons


def _location_reason(t: Translator, account: AccountView, location: LocationView) -> str | None:
    """What is missing about one address of an account that is up to date."""
    names = {"account": clean(account.label), "location": clean(location.label)}
    if location.nothing_known:
        dismissed = location.dismissed == "balance"
        return t("reason.balance_dismissed" if dismissed else "reason.nothing_given", **names)
    if location.stale and owes(location.amounts):
        if location.last_reported_at is None:
            return t("reason.location_never", **names)
        return t("reason.stale_location", moment=t.moment(location.last_reported_at), **names)
    if location.old_since is not None:
        return t("reason.old_amount", moment=t.moment(location.old_since), **names)
    return None


def _location_reasons(t: Translator, accounts: Iterable[AccountView]) -> list[Reason]:
    found = []
    for account in accounts:
        for location in account.locations:
            # The age of the whole account is told already, but not that nothing is known.
            if not account.stale or location.nothing_known:
                reason = _location_reason(t, account, location)
                # An address the provider dropped can be left out on the accounts page.
                link = "/accounts" if location.vanished and location.stale else None
                found += [] if reason is None else [Reason(reason, link)]
            if location.balance_unexplained:
                names = {"account": clean(account.label), "location": clean(location.label)}
                link = "/accounts" if dismissible(location, "balance") else None
                found.append(Reason(t("reason.balance_unexplained", **names), link))
    return found


def _refusal_reasons(
    t: Translator,
    accounts: Iterable[AccountView],
    next_check: Callable[[str], datetime | None],
    clock: Callable[[], datetime],
) -> list[str]:
    """Accounts whose provider did not want to answer, whatever state they are in."""
    reasons = []
    for account in {account.id: account for account in accounts}.values():
        label, expected = clean(account.label), next_check(account.id)
        if expected is None:
            reasons.append(t("reason.refused_and_paused", account=label))
        elif expected <= clock():
            # A check that is due counts as expected now, so the clock is read after asking.
            reasons.append(t("reason.refused", account=label))
        else:
            reasons.append(t("reason.refused_until", account=label, moment=t.moment(expected)))
    return reasons


def _limit_reasons(
    t: Translator, accounts: Iterable[AccountView], limited: Mapping[str, str]
) -> list[str]:
    found = {account.id: account for account in accounts if account.id in limited}
    return [
        t("reason.login_limit", account=clean(account.label), why=limited[account.id])
        for account in found.values()
    ]


def _waiting_for_owner(t: Translator, accounts: list[AccountView]) -> list[tuple[str, Reason]]:
    """The accounts that are paused until the owner signs in, each with what to say about it."""
    found = {account.id: account for account in accounts if account.state in PAUSED}
    return [
        (
            account_id,
            Reason(
                t("reason.waiting_sign_in", account=clean(account.label)),
                f"/accounts/{account_id}/signin",
            ),
        )
        for account_id, account in found.items()
    ]


def reasons(
    t: Translator,
    view: Overview,
    next_check: Callable[[str], datetime | None],
    clock: Callable[[], datetime],
    switched_off: Set[str],
    limited: Mapping[str, str],
    held: Set[str],
    missing: Iterable[str],
) -> list[Reason]:
    """Why the totals may not be the whole truth, in words.

    ``next_check`` tells when an account is checked next, or ``None`` if it waits for its owner.
    ``switched_off`` holds the accounts whose provider is not offered, and ``held`` those whose
    provider is being left alone. ``limited`` says why for each account that was not checked
    because of the login limit. ``missing`` says which services of a login no account has.
    """
    accounts = _accounts(view)
    off = [account for account in accounts if account.id in switched_off]
    on = [account for account in accounts if account.id not in switched_off]
    # A later run, such as one the login limit stopped, does not end the refusal.
    refused = [a for a in on if a.id in held or a.last_error in REFUSALS]
    first = [*map(Reason, _account_reasons(t, accounts)), *_location_reasons(t, accounts)]
    found: list[str] = []
    if off:
        found.append(t("reason.switched_off", accounts=_names(off)))
    found += _refusal_reasons(t, refused, next_check, clock)
    found += _limit_reasons(t, on, limited)
    if view.unknown_bills:
        found.append(t.count("reason.unknown_bills", view.unknown_bills))
    known = [account for account in accounts if account.last_success is not None]
    waiting = [a for a in known if a.state is AccountState.NEW and a.id not in switched_off]
    fine = (AccountState.NEW, AccountState.OK)
    told = limited.keys() | {account.id for account in refused}
    owners = _waiting_for_owner(t, [a for a in on if a.id not in told])
    told |= {account_id for account_id, _ in owners}
    troubled = [
        a
        for a in known
        # A check stopped by the login limit leaves the state as it was.
        if (a.state not in fine or a.last_error == ErrorCategory.LOGIN_LIMIT) and a.id not in told
    ]
    last = []
    if troubled:
        last.append(t("reason.problems", accounts=_names(troubled)))
    if waiting:
        last.append(t("reason.not_checked_yet", accounts=_names(waiting)))
    return first + [
        *(Reason(text, "/accounts") for text in missing),
        *(Reason(text) for text in found),
        *(reason for _, reason in owners),
        *(Reason(text) for text in last),
    ]


def mismatches(view: Overview) -> list[tuple[AccountView, LocationView]]:
    """Locations whose bills and balance disagree."""
    return [
        (account, location)
        for account in _accounts(view)
        for location in account.locations
        if location.amounts.mismatch
    ]


def nothing_text(amounts: Amounts, completeness: Completeness | None) -> str:
    """What to say where there is no amount: only complete data shows that there is none."""
    if completeness is Completeness.INCOMPLETE or amounts.incomplete or amounts.mismatch:
        return "data.unknown"
    return "data.none_known" if completeness is Completeness.STALE else "data.none"


def due_text(amounts: Amounts, completeness: Completeness | None) -> str:
    """The same for what is due now. "Nothing to pay" is only said if it is certain."""
    if amounts.unknown_bills or amounts.incomplete or amounts.mismatch:
        # Something is known to be there, only not how much.
        return "data.unknown"
    complete = completeness is Completeness.COMPLETE
    return "data.nothing_to_pay" if complete else "data.nothing_known"


def problem_text(account: AccountView) -> str:
    """What went wrong at the last check."""
    if account.last_error == ErrorCategory.LOGIN_LIMIT:
        # While the limit holds, the page says so with the time instead.
        return "health.limit_over"
    if account.last_error in CATEGORIES:
        return CATEGORIES[ErrorCategory(account.last_error)]
    if account.last_outcome is None:
        return "health.none"
    if _found_no_address(account):
        return "health.no_addresses"
    return _OUTCOMES.get(account.last_outcome, "health.none")


# Pages


def whole_minute(moment: datetime) -> datetime:
    """Rounded up, because pages show minutes and nobody should come back too early."""
    later = moment + timedelta(minutes=1, microseconds=-1)
    return later.replace(second=0, microsecond=0)


def renderer_of(request: Request) -> Renderer:
    """The renderer of the application."""
    renderer: Renderer = request.app.state.renderer
    return renderer


def find_account(request: Request, account_id: str) -> Account:
    """The account with this ID; anything else is an address that does not exist."""
    for account in request.app.state.services.repo.list_accounts():
        if account.id == account_id:
            found: Account = account
            return found
    raise HTTPException(404)


def is_busy(request: Request, account_id: str) -> bool:
    """Whether something is being done with an account. Only ask about one that exists."""
    locked: bool = request.app.state.services.runner.lock(account_id).locked()
    return locked


def provider_name(request: Request, connector: str) -> str:
    """The name of a provider, or its ID if it is not offered any more."""
    try:
        name: str = request.app.state.services.registry.get(connector).manifest.name
    except KeyError:
        return connector
    return name


def _polls(request: Request) -> int:
    """Which refresh in a row this is, 0 for a page the visitor opened."""
    text = request.query_params.get("poll", "")
    if not is_htmx(request) or not (text.isascii() and text.isdigit()) or len(text) > 3:
        return 0
    return int(text)


def live_page(
    request: Request,
    template: str,
    busy: bool,
    *,
    status: int = 200,
    **values: object,
) -> Response:
    """A page whose ``#live`` part refreshes itself, for a while, as long as ``busy``."""
    renderer, polls = renderer_of(request), _polls(request)
    again = page_address(request, poll=polls + 1) if busy and polls < _MOST_POLLS else None
    if polls and again:
        return renderer.page(request, "waiting.html", poll=again, here=page_address(request))
    # The refresh was meant for the line that says to wait.
    headers = {"HX-Retarget": "#live", "HX-Reselect": "#live"} if polls else None
    return page(
        request,
        template,
        status=status,
        headers=headers,
        busy=busy,
        poll=again,
        here=page_address(request),
        **values,
    )


def _unchecked(request: Request, t: Translator) -> str:
    """Why no check followed a sign-in, and when one does."""
    scheduler, about = request.app.state.services.scheduler, request.query_params.get("about", "")
    expected = scheduler.next_check(about)
    if expected is None or expected <= request.app.state.services.clock():
        return t(_SIGNED_IN_ONLY)
    if scheduler.held_until(about):
        return t("notice.signed_in_held", moment=t.moment(expected))
    if scheduler.is_cooling_down(about):
        return t("notice.signed_in_recent", moment=t.moment(expected))
    return t(_SIGNED_IN_ONLY)


def hold_mark(hold: datetime) -> str:
    """What a form sends along to say which refusal its page showed."""
    return hold.isoformat()


@dataclass(frozen=True, slots=True)
class HeldCheck:
    """A check that did not start because of a refusal, and can be asked for anyway."""

    account_id: str
    label: str
    until: datetime
    mark: str


def _held_check(request: Request) -> HeldCheck | None:
    """What the address says was held back, if a refusal holds for it now."""
    if NOTICES.get(request.query_params.get("notice", "")) != _CHECK_HELD:
        return None
    scheduler, about = request.app.state.services.scheduler, request.query_params.get("about", "")
    # Without a next check the account is paused, switched off or gone.
    hold = scheduler.held_until(about) if scheduler.next_check(about) else None
    if hold is None:
        return None
    label = find_account(request, about).label
    return HeldCheck(about, label, whole_minute(hold), hold_mark(hold))


def _limited_notice(request: Request, t: Translator) -> str | None:
    """From when the account in the address can be checked again, if the limit still says so."""
    scheduler, about = request.app.state.services.scheduler, request.query_params.get("about", "")
    until = scheduler.stopped_until(about)
    return None if until is None else t(_CHECK_LIMITED, moment=t.moment(whole_minute(until)))


def _notice(request: Request, held: HeldCheck | None) -> str | None:
    """What the last change led to, in words."""
    key = NOTICES.get(request.query_params.get("notice", ""))
    t = renderer_of(request).translator(request)
    if key is None:
        return None
    if key == _CHECK_HELD:
        return t(key, moment=t.moment(held.until)) if held else None
    if key == _CHECK_LIMITED:
        return _limited_notice(request, t)
    return _unchecked(request, t) if key == _SIGNED_IN_ONLY else t(key)


def page(
    request: Request,
    template: str,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    **values: object,
) -> Response:
    """A page for the administrator, with the notice a redirect may have brought."""
    held = _held_check(request)
    return renderer_of(request).page(
        request,
        template,
        status=status,
        headers=headers,
        notice=_notice(request, held),
        held_check=held,
        statuses=STATUSES,
        completeness_texts=COMPLETENESS,
        states=STATES,
        steps=STEPS,
        paused=PAUSED,
        **values,
    )
