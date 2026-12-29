"""The pages the owner looks at, and the changes made from them."""

import re
import unicodedata
from datetime import date, datetime
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Form
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bill_collector.config import Settings
from bill_collector.connectors.base import ErrorCategory
from bill_collector.domain.bills import today_in_bucharest
from bill_collector.overview import (
    AccountView,
    Dismissal,
    LocationView,
    Overview,
    balance_given_at,
    build_overview,
    counted_amounts,
    dismissal_mark,
    dismissible,
    location_view,
    month_view,
    other_balance,
    stop_counting,
    unsure,
    without,
)
from bill_collector.runner import PAUSED
from bill_collector.scheduler import REFUSALS
from bill_collector.storage.repo import (
    Account,
    AccountState,
    Bill,
    CheckRun,
    Dismissed,
    HouseholdInUseError,
    NotFoundError,
    Repo,
)
from bill_collector.web.auth import (
    MIN_PASSWORD,
    Auth,
    ThrottledError,
    WrongSecretError,
    local_path,
    password_problem,
    remember_browser,
)
from bill_collector.web.present import (
    Reason,
    due_text,
    find_account,
    groups,
    hold_mark,
    is_busy,
    live_page,
    mismatches,
    nothing_text,
    overdue_bills,
    page,
    problem_text,
    provider_name,
    reasons,
    renderer_of,
    whole_minute,
)
from bill_collector.web.rendering import PASSING
from bill_collector.web.stopped import why_stopped

_LONGEST_NAME = 60
_FIRST_YEAR, _LAST_YEAR = 2000, 2100
_MONTH = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")

router = APIRouter(default_response_class=HTMLResponse)


def _repo(request: Request) -> Repo:
    repo: Repo = request.app.state.services.repo
    return repo


def _overview(request: Request, household: str) -> Overview:
    services = request.app.state.services
    try:
        return build_overview(services.repo, services.clock(), household or None)
    except NotFoundError:
        raise HTTPException(404) from None


def _today(request: Request) -> date:
    return today_in_bucharest(request.app.state.services.clock())


def _last_run(request: Request, account_id: str) -> CheckRun | None:
    return next(iter(_repo(request).list_runs(account_id, 1)), None)


def _busy(request: Request) -> set[str]:
    accounts = _repo(request).list_accounts()
    return {account.id for account in accounts if is_busy(request, account.id)}


def _once(view: Overview) -> list[AccountView]:
    """Each account once, although it may be part of several households."""
    accounts = {a.id: a for household in view.households for a in household.accounts}
    return sorted(accounts.values(), key=lambda account: (account.label, account.id))


def _provider_names(request: Request) -> dict[str, str]:
    accounts = _repo(request).list_accounts()
    return {a.connector: provider_name(request, a.connector) for a in accounts}


def _switched_off(request: Request) -> set[str]:
    """The accounts whose provider is not offered."""
    registry = request.app.state.services.registry
    accounts = _repo(request).list_accounts()
    return {account.id for account in accounts if not registry.offers(account.connector)}


def _held(request: Request, accounts: list[AccountView]) -> dict[str, datetime]:
    """Until when each account whose provider is offered is left alone after a refusal."""
    scheduler, off = request.app.state.services.scheduler, _switched_off(request)
    holds = {a.id: scheduler.held_until(a.id) for a in accounts if a.id not in off}
    return {account_id: hold for account_id, hold in holds.items() if hold}


def _limited(request: Request, accounts: list[AccountView]) -> dict[str, str]:
    """For each account whose last check the login limit stopped, why, while it still holds."""
    t = renderer_of(request).translator(request)
    services, off = request.app.state.services, _switched_off(request)
    found = {}
    for account in accounts:
        stopped = account.last_error == ErrorCategory.LOGIN_LIMIT and account.id not in off
        limit = services.runner.attempts.limit(account.id) if stopped else None
        if limit is None:
            continue
        # The owner can check again only once nothing else stands in the way either.
        scheduler = services.scheduler
        others = (scheduler.cooling_until(account.id), scheduler.held_until(account.id))
        from_then = max([limit.until, *(other for other in others if other)])
        found[account.id] = t(limit.text, moment=t.moment(whole_minute(from_then)))
    return found


def _waits(request: Request, accounts: list[AccountView]) -> dict[str, list[str]]:
    """What each account is waiting for, in words."""
    t = renderer_of(request).translator(request)
    found: dict[str, list[str]] = {account.id: [] for account in accounts}
    for account_id, hold in _held(request, accounts).items():
        found[account_id].append(t("connect.held", moment=t.moment(whole_minute(hold))))
    for account_id, text in _limited(request, accounts).items():
        found[account_id].append(text)
    return found


def _problems(request: Request, accounts: list[AccountView]) -> dict[str, str]:
    """What the health page says about each account."""
    t, waits = renderer_of(request).translator(request), _waits(request, accounts)
    records = _repo(request).read_records()
    found = {}
    for account in accounts:
        key, texts = problem_text(account), waits[account.id]
        why = why_stopped(t, records, account.id)
        if why is not None:
            # A refused sign-in leaves the older reason; say what the provider answered since.
            note = records.stopped[account.id]
            since = account.last_error in REFUSALS and account.last_error != note.category
            texts = [*([t(key)] if since else []), why, *texts]
        elif not texts or key not in ("health.none", "health.limit_over"):
            texts = [t(key), *texts]
        found[account.id] = " ".join(texts)
    return found


def _missing(request: Request, view: Overview) -> list[str]:
    """A sentence for each service of a login that no account has."""
    t = renderer_of(request).translator(request)
    return [
        t(
            "reason.service_missing",
            provider=provider_name(request, service.connector),
            number=service.number,
        )
        for service in view.missing
    ]


def _reasons(request: Request, view: Overview) -> list[Reason]:
    t = renderer_of(request).translator(request)
    services, accounts = request.app.state.services, _once(view)
    return reasons(
        t,
        view,
        services.scheduler.next_check,
        services.clock,
        _switched_off(request),
        _limited(request, accounts),
        set(_held(request, accounts)),
        _missing(request, view),
    )


# What is shown


@router.get("/")
async def overview_page(request: Request, household: str = "") -> Response:
    """What has to be paid, and how far that can be trusted."""
    view, today, busy = _overview(request, household), _today(request), _busy(request)
    shown = _once(view)
    return live_page(
        request,
        "overview.html",
        any(account.id in busy for account in shown),
        view=view,
        today=today,
        selected=household,
        households=_repo(request).list_households(),
        sections=[(item, groups(item, today)) for item in view.households],
        overdue=overdue_bills(view),
        reasons=_reasons(request, view),
        mismatches=mismatches(view),
        nothing_text=nothing_text,
        due_text=due_text,
        busy_accounts=busy,
        switched_off=_switched_off(request),
        last_success=max((a.last_success for a in shown if a.last_success), default=None),
        providers=_provider_names(request),
    )


def _month(text: str, today: date) -> date:
    if not text:
        return today.replace(day=1)
    match = _MONTH.fullmatch(text)
    if match is None or not _FIRST_YEAR <= int(match[1]) <= _LAST_YEAR:
        raise HTTPException(404)
    return date(int(match[1]), int(match[2]), 1)


def _months_away(month: date, step: int) -> str | None:
    """The month before or after, as in the address."""
    count = month.year * 12 + month.month - 1 + step
    year = count // 12
    return f"{year}-{count % 12 + 1:02}" if _FIRST_YEAR <= year <= _LAST_YEAR else None


@router.get("/bills")
async def bills_page(request: Request, month: str = "", household: str = "") -> Response:
    """Every bill of one month, paid or not."""
    today = _today(request)
    first = _month(month, today)
    view = _overview(request, household)
    now = request.app.state.services.clock()
    rows = month_view(_repo(request), first.year, first.month, household or None, now=now)
    locations = [location for account in _all_accounts(view) for location in account.locations]

    def address(to: str | None, slug: str = household) -> str | None:
        """This page for another month or household."""
        if to is None:
            return None
        query = {"month": to} | ({"household": slug} if slug else {})
        return "/bills?" + urlencode(query)

    return page(
        request,
        "bills.html",
        rows=rows,
        month=first,
        this_month=f"{first:%Y-%m}",
        earlier=address(_months_away(first, -1)),
        later=address(_months_away(first, 1)),
        address=address,
        selected=household,
        households=_repo(request).list_households(),
        view=view,
        reasons=_reasons(request, view),
        balance_only=any(item.balance_counted is not None for item in locations),
        here=address(f"{first:%Y-%m}"),
    )


def _all_accounts(view: Overview) -> list[AccountView]:
    return [account for household in view.households for account in household.accounts]


@router.get("/accounts")
async def accounts_page(request: Request) -> Response:
    """Households, accounts and addresses, and the forms that change them."""
    repo, busy = _repo(request), _busy(request)
    view = _overview(request, "")
    views = {
        location.id: location for account in _all_accounts(view) for location in account.locations
    }
    return live_page(
        request,
        "accounts.html",
        bool(busy),
        accounts=_once(view),
        waits=_waits(request, _once(view)),
        records={account.id: account for account in repo.list_accounts()},
        locations={a.id: repo.list_locations(a.id) for a in repo.list_accounts()},
        views=views,
        dismissible=dismissible,
        runs={a.id: _last_run(request, a.id) for a in repo.list_accounts()},
        households=repo.list_households(),
        names={household.id: household.name for household in repo.list_households()},
        busy_accounts=busy,
        switched_off=_switched_off(request),
        providers=_provider_names(request),
        connectors=request.app.state.services.registry.all(),
        longest_name=_LONGEST_NAME,
    )


def _renewed(request: Request, accounts: list[AccountView]) -> dict[str, datetime | None]:
    """When the session was last obtained, for each account whose session is kept alive."""
    services = request.app.state.services
    return {
        account.id: services.repo.secret_updated_at(account.id, "session")
        for account in accounts
        if services.registry.offers(account.connector)
        and services.registry.get(account.connector).manifest.keep_alive is not None
    }


@router.get("/health")
async def health_page(request: Request) -> Response:
    """How the checks went, without addresses or anything about bills."""
    view = _overview(request, "")
    accounts = _once(view)
    return page(
        request,
        "health.html",
        missing=_missing(request, view),
        accounts=accounts,
        runs={account.id: _last_run(request, account.id) for account in accounts},
        providers=_provider_names(request),
        switched_off=_switched_off(request),
        problems=_problems(request, accounts),
        renewed=_renewed(request, accounts),
    )


# Changes


def _back_to(target: str, notice: str, **about: str) -> Response:
    """To a page of this site, which then says what happened."""
    url = urlsplit(local_path(target))
    query = [(k, v) for k, v in parse_qsl(url.query) if k not in PASSING]
    query += [("notice", notice), *about.items()]
    return RedirectResponse(f"{url.path}?{urlencode(query)}", 303)


def _tidy(text: str) -> str:
    """Written the same way whatever the device, and without spaces nobody sees."""
    return re.sub(" +", " ", unicodedata.normalize("NFC", text.strip()))


def _name(text: str) -> str | None:
    """A name as stored, or ``None`` if it is empty, too long or has invisible characters."""
    name = _tidy(text)
    return name if 0 < len(name) <= _LONGEST_NAME and name.isprintable() else None


@router.post("/households")
async def add_household(request: Request, name: Annotated[str, Form()] = "") -> Response:
    """Create a household."""
    wanted = _name(name)
    if wanted is None:
        return _back_to("/accounts", "name_invalid")
    _repo(request).add_household(wanted)
    return _back_to("/accounts", "household_added")


@router.post("/households/{household_id}/delete")
async def delete_household(request: Request, household_id: str) -> Response:
    """Delete a household nothing belongs to."""
    repo = _repo(request)
    if all(household.id != household_id for household in repo.list_households()):
        raise HTTPException(404)
    try:
        repo.delete_household(household_id)
    except HouseholdInUseError:
        return _back_to("/accounts", "household_in_use")
    return _back_to("/accounts", "household_deleted")


@router.post("/accounts")
async def add_account(
    request: Request,
    household: Annotated[str, Form()] = "",
    connector: Annotated[str, Form()] = "",
    label: Annotated[str, Form()] = "",
) -> Response:
    """Create an account and go on to its first sign-in."""
    offered = {item.manifest.id for item in request.app.state.services.registry.all()}
    if connector not in offered:
        raise HTTPException(404)
    wanted = _name(label)
    if wanted is None:
        return _back_to("/accounts", "name_invalid")
    repo = _repo(request)
    try:
        account = repo.add_account(household, connector, wanted)
    except NotFoundError:
        raise HTTPException(404) from None
    # Otherwise the scheduler would try to check it before there is a password.
    repo.set_state(account.id, AccountState.ACTION_REQUIRED)
    return RedirectResponse(f"/accounts/{account.id}/signin", 303)


def _delete_page(request: Request, account_id: str, *, wrong: bool = False) -> Response:
    account = find_account(request, account_id)
    repo = _repo(request)
    return page(
        request,
        "account_delete.html",
        status=422 if wrong else 200,
        account=account,
        locations=len(repo.list_locations(account.id)),
        bills=len(repo.list_bills(account.id)),
        wrong=wrong,
    )


@router.get("/accounts/{account_id}/delete")
async def delete_account_form(request: Request, account_id: str) -> Response:
    """Say what would be removed and ask for the label."""
    return _delete_page(request, account_id)


@router.post("/accounts/{account_id}/delete")
async def delete_account(
    request: Request, account_id: str, label: Annotated[str, Form()] = ""
) -> Response:
    """Delete an account with everything that belongs to it."""
    account = find_account(request, account_id)
    if _tidy(label) != _tidy(account.label):
        return _delete_page(request, account_id, wrong=True)
    if is_busy(request, account.id):
        return _back_to("/accounts", "account_busy")
    async with request.app.state.services.runner.lock(account.id):
        _repo(request).delete_account(account.id)
        request.app.state.signins.forget_account(account.id)
        request.app.state.services.runner.drop_unsaved(account.id)
    return _back_to("/accounts", "account_deleted")


def _find_location(request: Request, account_id: str, location_id: str) -> Account:
    """The account of an address; anything else is an address that does not exist."""
    account = find_account(request, account_id)
    if all(location.id != location_id for location in _repo(request).list_locations(account.id)):
        raise HTTPException(404)
    return account


@router.post("/accounts/{account_id}/locations/{location_id}")
async def assign_location(
    request: Request,
    account_id: str,
    location_id: str,
    household: Annotated[str, Form()] = "",
) -> Response:
    """Count an address towards another household, or towards that of its account again."""
    _find_location(request, account_id, location_id)
    repo = _repo(request)
    try:
        repo.assign_location(location_id, household or None)
    except NotFoundError:
        raise HTTPException(404) from None
    return _back_to("/accounts", "location_moved")


# Not counting what the provider dropped


def _what(text: str) -> Dismissed:
    if text == "location":
        return "location"
    if text == "balance":
        return "balance"
    raise HTTPException(404)


def _refused() -> Response:
    return _back_to("/accounts", "dismiss_refused")


def _stop_page(
    request: Request, account: Account, location_id: str, what: Dismissed, *, changed: bool = False
) -> Response:
    """Say what would stop counting and ask to confirm it."""
    records, now = _repo(request).read_records(), request.app.state.services.clock()
    view: LocationView = location_view(records, location_id, now)
    if not dismissible(view, what):
        return _refused()
    after = location_view(without(records, location_id, what), location_id, now)
    # A dismissed address leaves all it counts; without its balance it may still count bills.
    shown = view if what == "location" else after
    return page(
        request,
        "location_stop.html",
        status=409 if changed else 200,
        account=account,
        location=view,
        what=what,
        amounts=counted_amounts(shown),
        unsure=unsure(shown),
        nothing_left=what == "balance" and shown.nothing_known,
        other_balance=other_balance(view) if what == "location" else None,
        balance_given_at=balance_given_at(view),
        mark=dismissal_mark(view, what),
        changed=changed,
    )


@router.get("/accounts/{account_id}/locations/{location_id}/stop/{what}")
async def stop_counting_form(
    request: Request, account_id: str, location_id: str, what: str
) -> Response:
    """Ask before an address or its balance is left out of the totals."""
    account = _find_location(request, account_id, location_id)
    return _stop_page(request, account, location_id, _what(what))


@router.post("/accounts/{account_id}/locations/{location_id}/stop/{what}")
async def stop_counting_location(
    request: Request,
    account_id: str,
    location_id: str,
    what: str,
    shown: Annotated[str, Form()] = "",
) -> Response:
    """Leave an address or its balance out, if the provider really dropped it."""
    account = _find_location(request, account_id, location_id)
    wanted, now = _what(what), request.app.state.services.clock()
    outcome = stop_counting(_repo(request), location_id, wanted, shown, now)
    if outcome is Dismissal.CHANGED:
        return _stop_page(request, account, location_id, wanted, changed=True)
    return _back_to("/accounts", "dismissed") if outcome is Dismissal.DONE else _refused()


@router.post("/accounts/{account_id}/locations/{location_id}/count")
async def count_again(
    request: Request,
    account_id: str,
    location_id: str,
    target: Annotated[str, Form(alias="next")] = "/accounts",
) -> Response:
    """Count an address and its balance again. This can only add a debt, so nothing is asked."""
    _find_location(request, account_id, location_id)
    _repo(request).set_dismissed(location_id, None)
    return _back_to(target, "counted_again")


def _start_check(request: Request, account: Account, *, anyway: bool) -> str:
    """Start a check that goes on without this request, and say what came of it."""
    services = request.app.state.services
    if services.scheduler.check_now(account.id, anyway=anyway):
        return "check_started"
    if not services.registry.offers(account.connector):
        return "check_off"
    if account.state in PAUSED:
        return "check_paused"
    if is_busy(request, account.id):
        return "account_busy"
    if not anyway and services.scheduler.held_until(account.id):
        return "check_held"
    if services.scheduler.stopped_until(account.id):
        return "check_limited"
    if services.scheduler.cooling_until(account.id):
        return "check_too_soon"
    return "check_not_now"


def _checked(request: Request, account: Account, target: str, *, anyway: bool) -> Response:
    notice = _start_check(request, account, anyway=anyway)
    about = {"about": account.id} if notice in ("check_held", "check_limited") else {}
    return _back_to(target, notice, **about)


@router.post("/accounts/{account_id}/check")
async def check_now(
    request: Request, account_id: str, target: Annotated[str, Form(alias="next")] = "/"
) -> Response:
    """Start a check, or say why not."""
    return _checked(request, find_account(request, account_id), target, anyway=False)


@router.post("/accounts/{account_id}/check/anyway")
async def check_anyway(
    request: Request,
    account_id: str,
    hold: Annotated[str, Form()] = "",
    target: Annotated[str, Form(alias="next")] = "/",
) -> Response:
    """Check although the provider refused us, if it is the refusal the page showed."""
    account = find_account(request, account_id)
    current = request.app.state.services.scheduler.held_until(account.id)
    # A later one needs another look: without that it is an ordinary "Check now".
    shown = current is not None and hold == hold_mark(current)
    return _checked(request, account, target, anyway=shown)


def _shown(bill: Bill) -> str:
    """What the page showed as still to pay and as the total, to notice a change since.

    The template writes the same. Without the total, a bill of unknown remaining amount would
    look unchanged after its total was raised.
    """
    amounts = (bill.remaining, bill.total)
    return " of ".join("" if item is None else f"{item.minor} {item.currency}" for item in amounts)


@router.post("/bills/{bill_id}/paid")
async def mark_paid(
    request: Request,
    bill_id: str,
    paid: Annotated[str, Form()] = "",
    shown: Annotated[str, Form()] = "",
    target: Annotated[str, Form(alias="next")] = "/bills",
) -> Response:
    """Set or remove the owner's own mark on a bill."""
    repo = _repo(request)
    bill = next((item for item in repo.list_bills() if item.id == bill_id), None)
    if bill is None or paid not in ("0", "1"):
        raise HTTPException(404)
    if paid == "1" and shown != _shown(bill):
        # Otherwise an amount the owner has never seen would vanish from the totals.
        return _back_to(target, "paid_changed")
    repo.set_manual_paid(bill.id, paid == "1", request.app.state.services.clock())
    return _back_to(target, "paid_set" if paid == "1" else "paid_cleared")


# Settings


def _settings_page(
    request: Request,
    status: int = 200,
    errors: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> Response:
    settings: Settings = request.app.state.settings
    return page(
        request,
        "settings.html",
        status=status,
        headers=headers,
        settings=settings,
        errors=errors or {},
        minimum=MIN_PASSWORD,
    )


@router.get("/settings")
async def settings_page(request: Request) -> Response:
    """The language, the configuration without secrets, and the password form."""
    return _settings_page(request)


@router.post("/settings")
async def change_password(
    request: Request,
    current_password: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password_repeat: Annotated[str, Form()] = "",
) -> Response:
    """Change the administrator's password, which ends every session."""
    auth: Auth = request.app.state.auth
    cookies, t = request.app.state.cookies, renderer_of(request).translator(request)
    if errors := password_problem(t, password, password_repeat):
        return _settings_page(request, 422, errors)
    try:
        known_browser = await auth.change_password(
            current_password, password, cookies.get(request, "known_browser")
        )
    except ThrottledError as error:
        text = t("form.wait", seconds=error.seconds)
        return _settings_page(request, 429, {"": text}, {"Retry-After": str(error.seconds)})
    except WrongSecretError:
        return _settings_page(request, 401, {"current_password": t("signin.wrong_password")})
    request.app.state.signins.forget_all()
    response = RedirectResponse("/signin", 303)
    cookies.delete(response, "session")
    remember_browser(request, response, known_browser)
    return response
