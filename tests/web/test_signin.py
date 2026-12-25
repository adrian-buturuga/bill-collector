import asyncio
import io
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from website import NOW, RIGHT, Browser, Site, csrf_in, open_site, part, words

import bill_collector.connectors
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
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.simulated import SimulatedConnector
from bill_collector.domain.bills import LocationFacts
from bill_collector.domain.money import Money
from bill_collector.logs import configure_logging
from bill_collector.scheduler import slot_for
from bill_collector.storage.repo import AccountState, RunOutcome
from bill_collector.vault import VaultError
from bill_collector.web import signin, signin_pages
from bill_collector.web.present import CATEGORIES
from bill_collector.web.shield import _BODY_LIMIT

TYPED = "Hunter2-<&>-părolă"
SAVED = "an-older-password"
OLD = {"username": "owner", "password": SAVED}
HOSTILE = "<script>alert(1)</script>\"'>\u202e"
CODE = Challenge("code", "connector.simulated.enter_code", state={"login": "hidden-state"})
CHOICE = Challenge(
    "choice",
    "connector.simulated.choose_phone",
    (("key-1", "Phone 01"), ("key-2", HOSTILE)),
    {"login": "hidden-state"},
)

type Step = Callable[[Context, Any], Awaitable[Session | Challenge]]


def result(value: Session | Challenge | Exception) -> Step:
    async def step(ctx: Context, given: Any) -> Session | Challenge:
        if isinstance(value, Exception):
            raise value
        return value

    return step


class Scripted:
    """A provider that does what a test tells it and notes what it was sent."""

    manifest = Manifest(
        id="scripted",
        name="Scripted",
        hosts=frozenset({"scripted.invalid"}),
        fields=(
            Field("username", "connector.simulated.username", secret=False),
            Field("password", "connector.simulated.password", secret=True),
            Field(
                "scenario",
                "connector.simulated.scenario",
                secret=False,
                required=False,
                pattern="[a-z]+",
            ),
        ),
        interactive_login=True,
    )

    def __init__(self) -> None:
        self.logins: list[Credentials] = []
        self.answers: list[Reply] = []
        self.on_login = result({"token": "new"})
        self.on_answer = result({"token": "new"})
        self.reached = asyncio.Event()
        self.fetched = 0
        self.refreshed = 0
        self.expired = False

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        self.logins.append(credentials)
        self.reached.set()
        return await self.on_login(ctx, credentials)

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        self.answers.append(reply)
        self.reached.set()
        return await self.on_answer(ctx, reply)

    async def refresh(self, ctx: Context, session: Session) -> Session:
        self.refreshed += 1
        if self.expired:
            raise SessionExpired
        return session

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        self.fetched += 1
        if self.expired:
            raise SessionExpired
        home = LocationFacts("home", "Home", (), Money(0, "RON"))
        return Snapshot((home,), complete=True)


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


@pytest.fixture
def provider(site: Site) -> Scripted:
    scripted = Scripted()
    site.services.registry._connectors["scripted"] = scripted
    return scripted


@pytest.fixture
def browser(site: Site) -> Browser:
    browser = site.browser()
    browser.sign_in()
    return browser


def add_account(
    site: Site,
    connector: str = "scripted",
    *,
    saved: bool = False,
    state: AccountState = AccountState.ACTION_REQUIRED,
) -> str:
    households = site.repo.list_households() or [site.repo.add_household("Home")]
    account = site.repo.add_account(households[0].id, connector, "Digi")
    if saved:
        site.services.vault.store(account.id, "credentials", OLD)
        site.services.vault.store(account.id, "session", {"token": "old"})
    site.repo.set_state(account.id, state)
    return account.id


def step_in(page: httpx.Response) -> str:
    match = re.search(r'name="step" value="([^"]+)"', page.text)
    assert match is not None, "the page has no sign-in form"
    return match[1]


def path_of(account: str) -> str:
    return f"/accounts/{account}/signin"


def form_of(page: httpx.Response, **values: str) -> dict[str, str]:
    return {"csrf_token": csrf_in(page), "step": step_in(page), **values}


def log_in(browser: Browser, account: str, password: str = TYPED, **values: str) -> httpx.Response:
    page = browser.get(path_of(account))
    fields = {"field_username": "owner", "field_password": password, **values}
    return browser.post(path_of(account), **form_of(page, **fields))


def answer(browser: Browser, account: str, reply: str) -> httpx.Response:
    form = form_of(browser.get(path_of(account)), reply=reply)
    return browser.post(path_of(account) + "/answer", **form)


def stored(site: Site, account: str) -> tuple[Any, Any, AccountState]:
    vault = site.services.vault
    [state] = [item.state for item in site.repo.list_accounts() if item.id == account]
    return vault.load(account, "credentials"), vault.load(account, "session"), state


def pending(site: Site) -> dict[str, Any]:
    held: dict[str, Any] = site.app.state.signins._pending
    return held


def error(category: ErrorCategory, key: str = "rejected") -> ConnectorError:
    return ConnectorError(category, key)


REJECTED = error(ErrorCategory.INVALID_CREDENTIALS)
UNTOUCHED = (OLD, {"token": "old"}, AccountState.OK)


# From the form to a stored session


def test_sms_sign_in_from_start_to_first_check(site: Site, browser: Browser) -> None:
    account = add_account(site, "simulated_sms")
    page = browser.follow(log_in(browser, account, field_scenario="normal"))
    text = part(page, "signin")
    assert "Phone ending 01" in text and "Phone ending 02" in text
    assert stored(site, account)[:2] == (None, None)
    page = browser.follow(answer(browser, account, "1"))
    assert 'autocomplete="one-time-code"' in page.text
    done = answer(browser, account, " 123456 ")
    assert done.headers["location"] == "/?notice=signed_in"
    credentials, session, state = stored(site, account)
    assert credentials == {"username": "owner", "password": TYPED, "scenario": "normal"}
    assert session["token"].startswith("sim.normal.")
    assert pending(site) == {}
    site.settle()
    assert stored(site, account)[2] is AccountState.OK
    [run] = site.repo.list_runs(account, 5)
    assert run.outcome is RunOutcome.OK
    assert "125.50 RON" in words(browser.get("/"))


def test_a_sign_in_without_questions(site: Site, browser: Browser) -> None:
    account = add_account(site, "simulated")
    assert log_in(browser, account).headers["location"] == "/?notice=signed_in"
    site.settle()
    assert stored(site, account)[2] is AccountState.OK


def test_a_sign_in_that_cannot_be_counted_is_not_sent(
    site: Site, browser: Browser, provider: Scripted, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = add_account(site, state=AccountState.OK)

    def refuse(*args: object, **kwargs: object) -> None:
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(site.repo, "add_login_attempt", refuse)
    response = log_in(browser, account)
    assert response.status_code == 303
    page = browser.follow(response)
    assert "could not be recorded, so nothing was sent" in part(page, "signin")
    assert provider.logins == []
    assert stored(site, account) == (None, None, AccountState.OK)


def test_success_resumes_a_paused_account_within_the_cooldown(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.INVALID_CREDENTIALS)
    run = site.repo.start_run(account, NOW)
    site.repo.finish_run(run, RunOutcome.FAILED, ErrorCategory.INVALID_CREDENTIALS, 0, NOW)
    assert log_in(browser, account).headers["location"] == "/?notice=signed_in"
    site.settle()
    assert len(site.repo.list_runs(account, 5)) == 2
    assert stored(site, account)[2] is AccountState.OK


def test_a_check_that_cannot_start_is_not_promised(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    site.services.scheduler._stopping = True
    page = browser.follow(log_in(browser, account))
    assert "no check could start yet" in part(page, "notice")
    assert stored(site, account)[2] is AccountState.NEW


def record(
    site: Site, account: str, category: ErrorCategory | None = None, *, at: datetime | None = None
) -> None:
    """A check that ended with this problem, or with none."""
    outcome = RunOutcome.FAILED if category else RunOutcome.OK
    run = site.repo.start_run(account, at or site.now)
    site.repo.finish_run(run, outcome, category, 0, at or site.now)


def slot(site: Site, account: str, days: int = 0) -> datetime:
    day = (site.now + timedelta(days=days)).date()
    return slot_for(account, day, site.settings.window_start, site.settings.window_end)


def test_a_sign_in_soon_after_a_check_starts_none(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    record(site, account)
    page = browser.follow(log_in(browser, account))
    text = part(page, "notice")
    assert "The sign-in worked" in text and "15 minutes" in text and "Check now" in text
    tomorrow = slot(site, account, 1).astimezone(ZoneInfo("Europe/Bucharest"))
    assert f"expected on 24 Dec 2026, {tomorrow:%H:%M}" in text
    assert provider.fetched == 0 and len(site.repo.list_runs(account, 5)) == 1
    # The notice belongs to one account and does not stay in the links of the page.
    assert account not in re.sub(r"/accounts/[^\"]+", "", page.text)


@pytest.mark.parametrize(
    ("category", "minutes"),
    [
        # The cooldown was lifted, so it is not what stood in the way.
        (ErrorCategory.ACTION_REQUIRED, 1),
        # It was over.
        (None, 16),
    ],
)
def test_the_cooldown_is_only_blamed_if_it_applies(
    site: Site, browser: Browser, provider: Scripted, category: ErrorCategory | None, minutes: int
) -> None:
    account = add_account(site, saved=True)
    record(site, account, category)
    site.wait(minutes=minutes)
    site.services.scheduler._stopping = True
    page = browser.follow(log_in(browser, account))
    text = part(page, "notice")
    assert "no check could start yet" in text and "15 minutes" not in text


def test_a_notice_about_an_unknown_account_is_harmless(site: Site, browser: Browser) -> None:
    page = browser.get("/?notice=signed_in_only&about=x")
    assert page.status_code == 200 and "The sign-in worked" in part(page, "notice")


def test_a_pasted_text_is_asked_for_in_a_large_field(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(Challenge("paste", "connector.simulated.enter_code"))
    page = browser.follow(log_in(browser, account))
    assert "<textarea" in page.text and "5000 characters" in part(page, "signin")
    # The most expensive characters take twelve bytes each on the way here.
    longest = "\U0001f9fe" * 5000
    page = browser.follow(answer(browser, account, longest + "x"))
    text = part(page, "signin")
    assert "too long" in text and "5000" in text and "othing was sent" in text
    assert provider.answers == [] and "attempts left" not in text
    assert answer(browser, account, longest).headers["location"] == "/?notice=signed_in"
    assert provider.answers == [longest]


def test_the_largest_allowed_forms_fit_into_a_request(site: Site) -> None:
    rest = 1024
    for connector in site.services.registry.all():
        fields = len(connector.manifest.fields)
        assert fields * signin_pages._LONGEST_VALUE * 12 + rest <= _BODY_LIMIT
    assert max(signin_pages._LONGEST_REPLY.values()) * 12 + rest <= _BODY_LIMIT


# The form


def test_the_form_follows_the_manifest(site: Site, browser: Browser, provider: Scripted) -> None:
    page = browser.get(path_of(add_account(site)))
    inputs = {
        name: tag for tag, name in re.findall(r'(<input[^>]*name="field_(\w+)"[^>]*>)', page.text)
    }
    assert list(inputs) == ["username", "password", "scenario"]
    assert 'type="password"' in inputs["password"] and " required" in inputs["password"]
    # Or the browser would offer the administrator's own password.
    assert 'autocomplete="new-password"' in inputs["password"]
    assert " required" not in inputs["scenario"]


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"field_username": " "}, "username"),
        ({"field_password": ""}, "password"),
        ({"field_scenario": "Not Allowed"}, "scenario"),
        ({"field_username": "x" * 1025}, "username"),
        ({"field_password": "x" * 1025}, "password"),
    ],
)
def test_invalid_input_is_not_sent(
    site: Site, browser: Browser, provider: Scripted, values: dict[str, str], field: str
) -> None:
    account = add_account(site)
    page = browser.get(path_of(account))
    fields = {"field_username": "owner", "field_password": TYPED, **values}
    refused = browser.post(path_of(account), **form_of(page, **fields))
    assert refused.status_code == 422 and f'id="field_{field}-error"' in refused.text
    if any(len(value) > 1024 for value in values.values()):
        assert "too long" in part(refused, f"field_{field}-error")
        assert "1024" in part(refused, f"field_{field}-error")
    assert provider.logins == []
    assert not leaks(refused.text)
    # What was typed is still there, except for secrets, and the form still works.
    if field != "username":
        assert 'value="owner"' in refused.text
    again = form_of(refused, field_username="owner", field_password=TYPED)
    assert browser.post(path_of(account), **again).status_code == 303
    assert len(provider.logins) == 1


def leaks(text: str) -> bool:
    variants = [TYPED, SAVED, "Hunter2", "hidden-state", "123456"]
    return any(variant in text for variant in variants)


def test_secrets_appear_in_no_response(site: Site, provider: Scripted) -> None:
    seen: list[httpx.Response] = []

    class Watching(Browser):
        def send(self, method: str, path: str, **options: Any) -> httpx.Response:
            seen.append(super().send(method, path, **options))
            return seen[-1]

    browser = Watching(site.app, "http://127.0.0.1:8080", "192.0.2.7", site.loop)
    browser.sign_in()
    account = add_account(site, saved=True)
    provider.on_login = result(REJECTED)
    browser.follow(log_in(browser, account))
    log_in(browser, account, field_scenario="NO")
    provider.on_login = result(CODE)
    browser.follow(log_in(browser, account))
    provider.on_answer = result(REJECTED)
    browser.follow(answer(browser, account, "123456"))
    provider.on_answer = result({"token": "hidden-state"})
    answer(browser, account, "123456")
    site.settle()
    for path in ("/", "/bills", "/accounts", "/health", "/settings", path_of(account)):
        browser.get(path)
    browser.get(f"/accounts/{account}/delete")
    assert len(seen) > 20
    for response in seen:
        assert not leaks(response.text)
        assert not leaks(str(response.headers))


def test_a_stored_secret_is_only_said_to_be_saved(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True)
    page = browser.get(path_of(account))
    assert "Saved" in part(page, "field_password-hint")
    assert SAVED not in page.text
    assert not re.search(r'<input[^>]*type="password"[^>]*\svalue=', page.text)
    # Left empty, the stored one is used, and kept.
    assert log_in(browser, account, password="").status_code == 303
    assert provider.logins == [OLD]
    assert stored(site, account)[0] == OLD


@pytest.mark.parametrize("state", [AccountState.OK, AccountState.ACTION_REQUIRED])
def test_an_account_of_a_switched_off_provider_is_as_before_when_it_is_on_again(
    site: Site, browser: Browser, provider: Scripted, state: AccountState
) -> None:
    account = add_account(site, saved=True, state=state)
    del site.services.registry._connectors["scripted"]
    # Still there, under the only name that is left, and nothing is asked of the provider.
    assert "scripted" in browser.get("/accounts").text
    assert "not available in this installation" in words(browser.get(path_of(account)))
    assert stored(site, account) == (OLD, {"token": "old"}, state)
    site.services.registry._connectors["scripted"] = provider
    assert stored(site, account) == (OLD, {"token": "old"}, state)
    if state is AccountState.ACTION_REQUIRED:
        # It was waiting before, so it still does; the stored password is enough.
        assert log_in(browser, account, password="").status_code == 303
        assert provider.logins == [OLD]
    else:
        csrf = csrf_in(browser.get("/accounts"))
        answer = browser.post(f"/accounts/{account}/check", csrf_token=csrf)
        assert answer.headers["location"] == "/?notice=check_started"
        site.settle()
        assert provider.fetched == 1 and provider.logins == []


def test_a_stored_secret_can_be_replaced(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site, saved=True)
    log_in(browser, account)
    assert stored(site, account)[0] == {"username": "owner", "password": TYPED}


def test_credentials_that_cannot_be_read_are_asked_for_again(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    site.repo.put_secret(account, "credentials", b"damaged", NOW)
    page = browser.get(path_of(account))
    assert page.status_code == 200 and "Saved" not in words(page)
    log_in(browser, account)
    assert stored(site, account)[0] == {"username": "owner", "password": TYPED}


# Rejected


def test_a_rejected_password_changes_nothing(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result(REJECTED)
    page = browser.follow(log_in(browser, account))
    assert "did not accept" in part(page, "signin")
    assert stored(site, account) == UNTOUCHED
    # Neither the rejected password nor the stored one is sent without typing something.
    assert "Saved" not in words(page)
    assert log_in(browser, account, password="").status_code == 422
    assert len(provider.logins) == 1
    provider.on_login = result({"token": "new"})
    assert log_in(browser, account).status_code == 303
    assert stored(site, account)[1] == {"token": "new"}


@pytest.mark.parametrize("state", [AccountState.OK, AccountState.ACTION_REQUIRED])
def test_rejected_stored_credentials_pause_the_account(
    site: Site, browser: Browser, provider: Scripted, state: AccountState
) -> None:
    account = add_account(site, saved=True, state=state)
    provider.on_login = result(REJECTED)
    browser.follow(log_in(browser, account, password=""))
    assert stored(site, account) == (OLD, {"token": "old"}, AccountState.INVALID_CREDENTIALS)
    # Also after a restart, the same password is not sent again.
    site.app = site.start()
    site.services.registry._connectors["scripted"] = provider
    visitor = site.browser()
    visitor.sign_in()
    assert log_in(visitor, account, password="").status_code == 422
    assert len(provider.logins) == 1


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (error(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error"), "could not be reached"),
        (error(ErrorCategory.RATE_LIMITED, "http_status"), "too many requests"),
        (error(ErrorCategory.BLOCKED, "http_status"), "refuses"),
        (error(ErrorCategory.FORMAT_CHANGED, "surprise_key"), "different"),
        (error(ErrorCategory.ACTION_REQUIRED, "surprise_key"), "needs"),
        (error(ErrorCategory.ACTION_REQUIRED, "soap_fault"), "may have refused your details"),
        (SessionExpired(), "Start again"),
        (RuntimeError(f"{HOSTILE} {TYPED}"), "unexpected"),
        (VaultError(f"{HOSTILE} {TYPED}"), "unexpected"),
    ],
)
def test_failures_are_explained_and_change_nothing(
    site: Site, browser: Browser, provider: Scripted, raised: Exception, expected: str
) -> None:
    log = io.StringIO()
    root = logging.getLogger()
    before = (root.handlers, root.level)
    configure_logging(logging.DEBUG, log)
    try:
        account = add_account(site, saved=True, state=AccountState.OK)
        provider.on_login = result(raised)
        page = browser.follow(log_in(browser, account))
    finally:
        root.handlers, root.level = before
    assert expected.lower() in part(page, "signin").lower()
    assert "surprise_key" not in page.text and not leaks(page.text)
    assert stored(site, account) == UNTOUCHED
    assert pending(site) == {}
    assert len(provider.logins) == 1
    assert not leaks(log.getvalue()) and "alert(1)" not in log.getvalue()


def test_a_fault_at_sign_in_does_not_ask_to_sign_in(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result(error(ErrorCategory.ACTION_REQUIRED, "soap_fault"))
    page = browser.follow(log_in(browser, account))
    assert "needs you to sign in" not in part(page, "signin")


def test_a_token_saved_during_a_failed_sign_in_is_not_kept(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    async def save_and_fail(ctx: Context, given: Any) -> Session:
        ctx.save_session({"token": "half-way"})
        raise error(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")

    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = save_and_fail
    log_in(browser, account)
    assert stored(site, account) == UNTOUCHED


def test_a_session_that_cannot_be_saved_leaves_the_old_one(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result({"token": object()})
    page = browser.follow(log_in(browser, account))
    assert "unexpected" in part(page, "signin")
    assert stored(site, account) == UNTOUCHED


# Codes


def test_three_wrong_codes_and_the_sign_in_starts_again(site: Site, browser: Browser) -> None:
    account = add_account(site, "simulated_sms")
    simulated = site.services.registry.get("simulated_sms")
    assert isinstance(simulated, SimulatedConnector)
    log_in(browser, account)
    answer(browser, account, "0")
    for left in ("2 attempts left", "1 attempt left"):
        page = browser.follow(answer(browser, account, "000000"))
        assert left in part(page, "signin")
    page = browser.follow(answer(browser, account, "000000"))
    assert "Start again" in part(page, "signin")
    assert 'name="field_username"' in page.text and pending(site) == {}
    # Nothing started again by itself.
    assert simulated.provider.logins == 1
    log_in(browser, account)
    answer(browser, account, "0")
    assert answer(browser, account, "123456").headers["location"] == "/?notice=signed_in"


def test_a_failed_answer_may_be_repeated_by_the_owner_only(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(CHOICE)
    provider.on_answer = result(error(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error"))
    log_in(browser, account)
    for _ in range(3):
        browser.get(path_of(account))
    # No text message before the owner asks for one.
    assert provider.answers == []
    page = browser.follow(answer(browser, account, "0"))
    assert "Phone 01" in page.text and provider.answers == ["key-1"]


@pytest.mark.parametrize("category", [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED])
def test_a_provider_that_refuses_is_left_alone(
    site: Site, browser: Browser, provider: Scripted, category: ErrorCategory
) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    provider.on_answer = result(error(category, "http_status"))
    log_in(browser, account)
    answer(browser, account, "1")
    assert pending(site) == {}


def test_an_answer_that_is_not_offered_is_not_sent(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(CHOICE)
    page = browser.follow(log_in(browser, account))
    assert "<script>" not in page.text and "\u202e" not in page.text
    assert "alert(1)" in part(page, "signin")
    assert "key-1" not in page.text
    for reply in ("2", "-1", "key-1", "", "٠"):
        page = browser.follow(answer(browser, account, reply))
        assert "Phone 01" in page.text
    assert provider.answers == []
    # That does not count as a wrong code.
    provider.on_answer = result(CODE)
    page = browser.follow(answer(browser, account, "1"))
    assert provider.answers == ["key-2"] and 'autocomplete="one-time-code"' in page.text


def test_a_provider_that_repeats_its_question_gets_three_answers(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = provider.on_answer = result(CODE)
    log_in(browser, account)
    for reply in ("1", "2", "3"):
        page = browser.follow(answer(browser, account, reply))
    assert "Start again" in part(page, "signin") and pending(site) == {}
    assert len(provider.logins) == 1


def test_a_question_without_answers_ends_the_sign_in(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(Challenge("choice", "connector.simulated.choose_phone"))
    page = browser.follow(log_in(browser, account))
    assert "different" in part(page, "signin") and pending(site) == {}


# Whose challenge it is and how long it lives


def test_another_session_cannot_answer(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    other = site.browser()
    other.sign_in()
    theirs = other.get(path_of(account))
    assert 'name="field_username"' in theirs.text
    form = form_of(page, reply="1") | {"csrf_token": csrf_in(theirs)}
    answered = other.post(path_of(account) + "/answer", **form)
    assert "Nothing was sent" in part(other.follow(answered), "signin")
    assert provider.answers == []
    # The owner of the challenge is not disturbed.
    assert answer(browser, account, "1").headers["location"] == "/?notice=signed_in"


def test_a_challenge_expires_after_ten_minutes(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    site.wait(minutes=9, seconds=59)
    assert "one-time-code" in browser.get(path_of(account)).text
    site.wait(seconds=1)
    late = browser.post(path_of(account) + "/answer", **form_of(page, reply="1"))
    text = part(browser.follow(late), "signin")
    assert "Nothing was sent" in text and "Start again" in text
    assert provider.answers == [] and pending(site) == {}
    assert stored(site, account) == UNTOUCHED
    assert len(provider.logins) == 1
    log_in(browser, account)
    assert answer(browser, account, "1").headers["location"] == "/?notice=signed_in"


def test_credentials_leave_the_memory_without_a_visit(
    site: Site, browser: Browser, provider: Scripted, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(signin, "LIFETIME", timedelta(milliseconds=20))
    account = add_account(site)
    provider.on_login = result(CODE)
    log_in(browser, account)
    assert len(pending(site)) == 1
    site.run(asyncio.sleep(0.1))
    assert pending(site) == {}


def test_a_restart_between_question_and_answer(site: Site, browser: Browser) -> None:
    account = add_account(site, "simulated_sms")
    page = browser.follow(log_in(browser, account))
    app = site.start()
    simulated = site.services.registry.get("simulated_sms")
    assert isinstance(simulated, SimulatedConnector)
    after = Browser(app, "http://127.0.0.1:8080", "192.0.2.7", site.loop)
    after.client.cookies = browser.client.cookies
    answered = after.post(path_of(account) + "/answer", **form_of(page, reply="0"))
    page = after.follow(answered)
    assert "Start again" in part(page, "signin") and 'name="field_username"' in page.text
    assert simulated.provider.logins == 0
    assert stored(site, account)[:2] == (None, None)


def test_signing_out_drops_the_challenge(site: Site, browser: Browser, provider: Scripted) -> None:
    first, second = add_account(site), add_account(site)
    provider.on_login = result(CODE)
    log_in(browser, first)
    other = site.browser()
    other.sign_in()
    log_in(other, second)
    browser.post("/signout", csrf_token=csrf_in(browser.get("/")))
    assert list(pending(site)) == [second]


def test_a_new_password_drops_every_challenge(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    provider.on_login = result(CODE)
    log_in(browser, add_account(site))
    form = {"password": "a new long password", "password_repeat": "a new long password"}
    page = browser.get("/settings")
    browser.post("/settings", csrf_token=csrf_in(page), current_password=RIGHT, **form)
    assert pending(site) == {}


def test_a_challenge_for_a_session_that_ended_meanwhile_is_dropped(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    async def sign_out_meanwhile(ctx: Context, given: Any) -> Challenge:
        site.repo.delete_old_sessions(NOW, NOW)
        return CODE

    provider.on_login = sign_out_meanwhile
    log_in(browser, add_account(site))
    assert pending(site) == {}


def test_only_a_few_can_be_pending(site: Site, browser: Browser, provider: Scripted) -> None:
    provider.on_login = result(CODE)
    accounts = [add_account(site) for _ in range(signin.MOST_PENDING + 2)]
    for account in accounts:
        log_in(browser, account)
        site.wait(seconds=1)
    # The oldest make way.
    assert list(pending(site)) == accounts[2:]


def test_the_step_of_a_question_does_not_sign_in_again(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    browser.post(path_of(account), **form_of(page, field_username="a", field_password=TYPED))
    assert len(provider.logins) == 1


def test_the_owner_can_start_again(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    again = browser.post(path_of(account) + "/restart", csrf_token=csrf_in(page))
    assert 'name="field_username"' in browser.follow(again).text
    assert pending(site) == {} and len(provider.logins) == 1


# Twice, at once, and slowly


def test_the_same_form_twice_signs_in_once(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(REJECTED)
    form = form_of(browser.get(path_of(account)), field_username="a", field_password=TYPED)
    for _ in range(2):
        page = browser.follow(browser.post(path_of(account), **form))
        # The second one still says how the first went.
        assert "did not accept" in part(page, "signin")
    assert len(provider.logins) == 1


@pytest.mark.parametrize("what", ["login", "answer"])
def test_a_double_click_is_one_step(
    site: Site, browser: Browser, provider: Scripted, what: str
) -> None:
    account = add_account(site)
    held = asyncio.Event()

    async def slowly(ctx: Context, given: Any) -> Session:
        await held.wait()
        return {"token": "new"}

    path = path_of(account)
    if what == "login":
        provider.on_login = slowly
        form = form_of(browser.get(path), field_username="a", field_password=TYPED)
    else:
        provider.on_login, provider.on_answer = result(CODE), slowly
        form = form_of(browser.follow(log_in(browser, account)), reply="1")
        path += "/answer"
    provider.reached.clear()

    async def both() -> list[httpx.Response]:
        first = asyncio.create_task(browser.client.post(path, data=form))
        await provider.reached.wait()
        # The second answer comes at once instead of waiting for the provider.
        second = await asyncio.wait_for(browser.client.post(path, data=form), 5)
        waiting = await asyncio.wait_for(browser.client.get(path_of(account)), 5)
        held.set()
        return [await first, second, waiting]

    first, second, waiting = site.run(both())
    assert first.headers["location"] == "/?notice=signed_in"
    assert second.headers["location"] == path_of(account)
    assert "An account is being worked on" in words(waiting)
    assert 'name="step"' not in waiting.text
    assert len(provider.logins) == 1 and len(provider.answers) == (what == "answer")


def test_two_tabs_share_one_sign_in(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login, provider.on_answer = result(CODE), result(REJECTED)
    second_tab = browser.get(path_of(account))
    log_in(browser, account)
    form = form_of(second_tab, field_username="a", field_password=SAVED)
    page = browser.follow(browser.post(path_of(account), **form))
    # No second login, so no second text message; the tab catches up instead.
    assert len(provider.logins) == 1 and "one-time-code" in page.text
    first_tab = browser.get(path_of(account))
    assert step_in(first_tab) == step_in(page)
    path = path_of(account) + "/answer"
    browser.post(path, **form_of(first_tab, reply="1"))
    late = browser.follow(browser.post(path, **form_of(page, reply="2")))
    assert provider.answers == ["1"]
    assert "2 attempts left" in part(late, "signin")
    provider.on_answer = result({"token": "new"})
    assert answer(browser, account, "3").headers["location"] == "/?notice=signed_in"
    assert provider.answers == ["1", "3"]


def test_a_sign_in_on_another_device_replaces_the_first(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    other = site.browser()
    other.sign_in()
    log_in(other, account)
    browser.post(path_of(account) + "/answer", **form_of(page, reply="1"))
    assert provider.answers == []
    assert answer(other, account, "2").headers["location"] == "/?notice=signed_in"


def test_a_busy_account_is_told_at_once(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    form = form_of(browser.get(path_of(account)), field_username="a", field_password=TYPED)
    lock = site.services.runner.lock(account)
    site.run(lock.acquire())
    browser.post(path_of(account), **form)
    assert provider.logins == []
    lock.release()
    page = browser.get(path_of(account))
    assert "Nothing was sent" in part(page, "signin")
    # The form was not used up.
    page = browser.follow(browser.post(path_of(account), **form))
    form = form_of(page, reply="1")
    site.run(lock.acquire())
    browser.post(path_of(account) + "/answer", **form)
    browser.post(path_of(account) + "/restart", csrf_token=form["csrf_token"])
    assert provider.answers == []
    lock.release()
    done = browser.post(path_of(account) + "/answer", **form)
    assert done.headers["location"] == "/?notice=signed_in"


@pytest.mark.parametrize("what", ["login", "answer"])
def test_a_slow_provider_does_not_hold_the_account(
    site: Site,
    browser: Browser,
    provider: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    async def never(ctx: Context, given: Any) -> Session:
        await asyncio.Event().wait()
        raise AssertionError

    account = add_account(site, saved=True, state=AccountState.OK)
    monkeypatch.setattr(signin, "TIME_LIMIT", timedelta(milliseconds=50))
    if what == "login":
        provider.on_login = never
        page = browser.follow(log_in(browser, account, password=""))
    else:
        provider.on_login, provider.on_answer = result(CODE), never
        log_in(browser, account)
        page = browser.follow(answer(browser, account, "1"))
    assert "did not answer in time" in part(page, "signin")
    assert not site.services.runner.lock(account).locked()
    assert stored(site, account) == UNTOUCHED
    assert len(provider.logins) == 1
    # The code may have arrived, so it counts, and the owner may try once more.
    assert ("2 attempts left" in words(page)) == (what == "answer")


def test_a_step_may_take_sixty_seconds(
    site: Site, browser: Browser, provider: Scripted, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float | None] = []

    def timeout(delay: float | None) -> asyncio.Timeout:
        limits.append(delay)
        return real(delay)

    real = asyncio.timeout
    account = add_account(site)
    provider.on_login = result(CODE)
    monkeypatch.setattr(asyncio, "timeout", timeout)
    log_in(browser, account)
    answer(browser, account, "1")
    assert limits[:2] == [60, 60]


# Secrets and questions, one rule at a time


def test_a_secret_is_left_out_of_the_values_to_show(provider: Scripted) -> None:
    fields = provider.manifest.fields
    for typed in (None, {"username": "owner", "password": TYPED}):
        shown = {item.name: item for item in signin_pages._Entries(fields, OLD, typed).inputs()}
        assert shown["username"].value == "owner"
        assert shown["password"].value == "" and shown["password"].saved


def test_a_password_field_never_has_a_value(site: Site) -> None:
    source = (
        """{% from "_forms.html" import field %}{{ field("x", "X", type=kind, value="abc") }}"""
    )
    template = site.app.state.renderer._templates.from_string(source)
    assert 'value="abc"' in template.render(kind="text")
    assert "abc" not in template.render(kind="password")


def test_a_rejection_is_forgotten_after_a_success(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result(REJECTED)
    log_in(browser, account)
    assert "Saved" not in words(browser.get(path_of(account)))
    provider.on_login = result({"token": "new"})
    log_in(browser, account)
    site.settle()
    assert "Saved" in words(browser.get(path_of(account)))
    log_in(browser, account, password="")
    assert provider.logins[-1]["password"] == TYPED


@pytest.mark.parametrize("looks", [False, True])
def test_a_question_that_gets_too_old_while_its_answer_is_checked(
    site: Site, browser: Browser, provider: Scripted, looks: bool
) -> None:
    account = add_account(site)

    async def slowly(ctx: Context, given: Any) -> Session:
        site.wait(minutes=10)
        if looks:
            # Which must not forget the question before its answer is known.
            await browser.client.get(path_of(account))
        raise REJECTED

    provider.on_login, provider.on_answer = result(CODE), slowly
    log_in(browser, account)
    page = browser.follow(answer(browser, account, "1"))
    text = part(page, "signin")
    assert "did not accept" in text and "Start again" in text and "attempts left" not in text
    assert 'name="field_username"' in page.text and pending(site) == {}


@pytest.mark.parametrize("ending", [CODE, REJECTED, {"token": "new"}])
def test_signing_out_while_an_answer_is_checked(
    site: Site, browser: Browser, provider: Scripted, ending: Session | Challenge | Exception
) -> None:
    account = add_account(site)

    async def sign_out_meanwhile(ctx: Context, given: Any) -> Session | Challenge:
        await browser.client.post("/signout", data={"csrf_token": token})
        return await result(ending)(ctx, given)

    provider.on_login, provider.on_answer = result(CODE), sign_out_meanwhile
    page = browser.follow(log_in(browser, account))
    token = csrf_in(page)
    browser.post(path_of(account) + "/answer", **form_of(page, reply="1"))
    # Neither the credentials nor a note stays behind for a session that is over.
    assert pending(site) == {} and site.app.state.signins._notes == {}


def test_notes_are_removed_at_sign_out(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login = result(REJECTED)
    log_in(browser, account)
    other = site.browser()
    other.sign_in()
    log_in(other, account)
    assert len(site.app.state.signins._notes) == 2
    browser.post("/signout", csrf_token=csrf_in(browser.get("/")))
    assert len(site.app.state.signins._notes) == 1
    assert "did not accept" in part(other.get(path_of(account)), "signin")


# A provider that refuses

REFUSALS = [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED]
SIX_HOURS = timedelta(hours=6)


def try_anyway(browser: Browser, account: str) -> httpx.Response:
    page = browser.get(path_of(account))
    return browser.post(path_of(account) + "/anyway", csrf_token=csrf_in(page))


@pytest.mark.parametrize("category", REFUSALS)
@pytest.mark.parametrize("what", ["login", "answer"])
def test_a_refusal_is_recorded_as_a_failed_check(
    site: Site, browser: Browser, provider: Scripted, category: ErrorCategory, what: str
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    refusal = result(error(category, "http_status"))
    if what == "login":
        provider.on_login = refusal
    else:
        provider.on_login, provider.on_answer = result(CODE), refusal
    log_in(browser, account)
    if what == "answer":
        assert site.repo.list_runs(account, 5) == []
        answer(browser, account, "1")
    [run] = site.repo.list_runs(account, 5)
    assert (run.outcome, run.category, run.finished_at) == (RunOutcome.FAILED, category, site.now)
    assert stored(site, account) == UNTOUCHED


@pytest.mark.parametrize(
    "raised",
    [
        REJECTED,
        error(ErrorCategory.PROVIDER_UNAVAILABLE),
        error(ErrorCategory.FORMAT_CHANGED),
        error(ErrorCategory.ACTION_REQUIRED),
        RuntimeError("no"),
    ],
)
def test_other_failures_are_not_recorded_as_checks(
    site: Site, browser: Browser, provider: Scripted, raised: Exception
) -> None:
    account = add_account(site)
    provider.on_login = result(raised)
    log_in(browser, account)
    assert site.repo.list_runs(account, 5) == []


def look(site: Site, at: datetime) -> None:
    """Let the scheduler look once, as it does every 30 seconds."""
    site.now = at

    async def once() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(site.services.scheduler.run(stop))
        await asyncio.sleep(0)
        if started := list(site.services.scheduler._tasks.values()):
            await asyncio.wait(started)
        stop.set()
        await running

    site.run(once())


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("category", REFUSALS)
@pytest.mark.parametrize("what", ["daily", "retry", "keep_alive"])
def test_a_refused_sign_in_stops_automatic_requests(
    site: Site, provider: Scripted, category: ErrorCategory, what: str, restarted: bool
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    if what == "keep_alive":
        provider.manifest = replace(provider.manifest, keep_alive=timedelta(minutes=20))
    today = slot(site, account)
    refused = today + timedelta(minutes=1)
    if what == "daily":
        record(site, account, at=today - timedelta(days=1))
        refused = today - timedelta(minutes=10)
    else:
        down = ErrorCategory.PROVIDER_UNAVAILABLE
        record(site, account, down if what == "retry" else None, at=today)
    site.now = refused
    browser = site.browser()
    browser.sign_in()
    provider.on_login = result(error(category, "http_status"))
    log_in(browser, account)
    if restarted:
        site.app = site.start()
        site.services.registry._connectors["scripted"] = provider
    for after in (timedelta(minutes=10), timedelta(minutes=59), SIX_HOURS - timedelta(seconds=1)):
        look(site, refused + after)
    assert provider.fetched == provider.refreshed == 0
    look(site, refused + SIX_HOURS)
    # The refusal was the last attempt of its day; only a check not made yet follows.
    assert provider.fetched == (what == "daily")
    assert provider.refreshed == (what == "keep_alive")
    look(site, slot(site, account, 1))
    assert provider.fetched == 1 + (what == "daily")


# A password whose fate is unclear

UNCLEAR = [
    error(ErrorCategory.FORMAT_CHANGED),
    error(ErrorCategory.ACTION_REQUIRED),
    SessionExpired(),
    RuntimeError("no"),
]
LATER = error(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")
MINUTE = timedelta(minutes=1)


def before_the_slot(site: Site, provider: Scripted, **options: Any) -> str:
    """An account that is fine and checked in a minute, signing in without any question."""
    provider.manifest = replace(provider.manifest, interactive_login=False)
    account = add_account(site, saved=True, state=AccountState.OK, **options)
    record(site, account, at=slot(site, account, -1))
    site.now = slot(site, account) - MINUTE
    return account


def signed_in_browser(site: Site) -> Browser:
    browser = site.browser()
    browser.sign_in()
    return browser


def restart(site: Site, provider: Scripted) -> None:
    site.app = site.start()
    site.services.registry._connectors["scripted"] = provider


async def expired(ctx: Context, session: Session) -> Session:
    raise SessionExpired


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize(
    "ending", [*UNCLEAR, CODE, {"token": object()}], ids=lambda ending: type(ending).__name__
)
def test_the_stored_password_is_not_sent_again_after_an_unclear_sign_in(
    site: Site,
    provider: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    ending: Any,
    restarted: bool,
) -> None:
    account, start = before_the_slot(site, provider), site.now
    provider.on_login = result(ending)
    log_in(signed_in_browser(site), account, password="")
    assert provider.logins == [OLD]
    assert stored(site, account) == (OLD, {"token": "old"}, AccountState.ACTION_REQUIRED)
    if restarted:
        restart(site, provider)
    # The session is over, so any check would have to send the password.
    monkeypatch.setattr(provider, "refresh", expired)
    for after in (1, 16, 60, 24 * 60, 48 * 60):
        look(site, start + after * MINUTE)
    assert provider.logins == [OLD] and provider.fetched == 0
    # The owner can always go on, with the same password too. Looking stopped the scheduler.
    restart(site, provider)
    provider.on_login = result({"token": "new"})
    done = log_in(signed_in_browser(site), account, password="")
    assert done.headers["location"] == "/?notice=signed_in"
    site.settle()
    assert stored(site, account) == (OLD, {"token": "new"}, AccountState.OK)


def test_the_account_is_paused_before_the_password_is_sent(site: Site, provider: Scripted) -> None:
    account = before_the_slot(site, provider)
    seen: list[tuple[AccountState, datetime | None]] = []

    async def look_around(ctx: Context, given: Any) -> Session:
        [found] = [item for item in site.repo.list_accounts() if item.id == account]
        seen.append((found.state, found.last_sign_in_at))
        return {"token": "new"}

    provider.on_login = look_around
    log_in(signed_in_browser(site), account, password="")
    # A kill at this moment leaves exactly this behind.
    assert seen == [(AccountState.ACTION_REQUIRED, site.now)]


def test_nothing_is_sent_if_the_attempt_cannot_be_written_down(
    site: Site, provider: Scripted, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: object, **options: object) -> None:
        raise OSError("disk full")

    account = before_the_slot(site, provider)
    monkeypatch.setattr(site.repo, "begin_sign_in", full)
    browser = signed_in_browser(site)
    page = browser.follow(log_in(browser, account, password=""))
    assert "unexpected" in part(page, "signin") and provider.logins == []
    assert stored(site, account) == UNTOUCHED


def test_the_stored_password_with_another_name_is_the_stored_password(
    site: Site, provider: Scripted
) -> None:
    account = before_the_slot(site, provider)
    provider.on_login = result(UNCLEAR[0])
    log_in(signed_in_browser(site), account, password="", field_username="somebody")
    assert stored(site, account)[2] is AccountState.ACTION_REQUIRED


def test_a_new_password_does_not_pause_the_account(site: Site, provider: Scripted) -> None:
    account = before_the_slot(site, provider)
    provider.on_login = result(UNCLEAR[0])
    log_in(signed_in_browser(site), account)
    assert stored(site, account) == UNTOUCHED


def test_rejected_details_stay_rejected_after_an_unclear_sign_in(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.INVALID_CREDENTIALS)
    provider.on_login = result(UNCLEAR[0])
    log_in(browser, account, password=SAVED)
    assert provider.logins == [OLD]
    assert stored(site, account)[2] is AccountState.INVALID_CREDENTIALS


def test_a_question_does_not_pause_an_account_that_only_a_person_signs_in(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    provider.on_login = result(CODE)
    log_in(browser, account, password="")
    # Its checks never send the password, and the old session may still be good.
    assert stored(site, account) == UNTOUCHED


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("password", ["", TYPED], ids=["stored", "typed"])
@pytest.mark.parametrize("ending", [LATER, REJECTED, None], ids=["down", "rejected", "slow"])
def test_a_guided_attempt_keeps_the_next_check_away_for_fifteen_minutes(
    site: Site,
    provider: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    ending: Exception | None,
    password: str,
    restarted: bool,
) -> None:
    async def never(ctx: Context, given: Any) -> Session:
        await asyncio.Event().wait()
        raise AssertionError

    account, start = before_the_slot(site, provider), site.now
    monkeypatch.setattr(signin, "TIME_LIMIT", timedelta(milliseconds=50))
    provider.on_login = never if ending is None else result(ending)
    log_in(signed_in_browser(site), account, password=password)
    if ending is REJECTED and not password:
        assert stored(site, account)[2] is AccountState.INVALID_CREDENTIALS
        return
    assert stored(site, account) == UNTOUCHED
    if restarted:
        restart(site, provider)
    site.now = start + MINUTE
    assert site.services.scheduler.next_check(account) == start + 15 * MINUTE
    browser = signed_in_browser(site)
    form = csrf_in(browser.get("/"))
    page = browser.follow(browser.post(f"/accounts/{account}/check", csrf_token=form))
    assert "less than 15 minutes ago" in part(page, "notice")
    for seconds in (60, 5 * 60, 15 * 60 - 1):
        look(site, start + timedelta(seconds=seconds))
    assert provider.fetched == 0 and len(provider.logins) == 1
    look(site, start + 15 * MINUTE)
    assert provider.fetched == 1


def test_an_answer_counts_as_an_attempt_too(site: Site, provider: Scripted) -> None:
    account, start = before_the_slot(site, provider), site.now
    provider.manifest = replace(provider.manifest, interactive_login=True)
    provider.on_login, provider.on_answer = result(CODE), result(LATER)
    browser = signed_in_browser(site)
    log_in(browser, account)
    site.wait(minutes=5)
    answer(browser, account, "1")
    look(site, start + 19 * MINUTE)
    assert provider.fetched == 0
    look(site, start + 20 * MINUTE)
    assert provider.fetched == 1


@pytest.mark.parametrize("category", REFUSALS)
@pytest.mark.parametrize("source", ["check", "keep_alive", "sign_in", "sign_in_restarted"])
def test_a_sign_in_after_a_refusal_must_be_confirmed(
    site: Site, browser: Browser, provider: Scripted, category: ErrorCategory, source: str
) -> None:
    account = add_account(site, saved=True, state=AccountState.OK)
    earlier = form_of(browser.get(path_of(account)), field_username="a", field_password=TYPED)
    if source == "check":
        record(site, account, category)
    elif source == "keep_alive":
        site.services.scheduler._answers[account] = (site.now, category)
    else:
        provider.on_login = result(error(category, "http_status"))
        log_in(browser, account)
        provider.logins.clear()
    if source == "sign_in_restarted":
        site.app = site.start()
        site.services.registry._connectors["scripted"] = provider
        cookies = browser.client.cookies
        browser = site.browser()
        browser.client.cookies = cookies
    provider.on_login = result({"token": "new"})
    site.wait(minutes=20)
    page = browser.get(path_of(account))
    text = part(page, "signin")
    assert "16:00" in text and "Try anyway" in text
    assert "field_password" not in page.text and not leaks(page.text)
    # A form opened before the refusal does not get around that.
    refused = browser.post(path_of(account), **earlier)
    assert "Try anyway" in part(browser.follow(refused), "signin")
    assert provider.logins == []
    page = browser.follow(try_anyway(browser, account))
    assert "field_password" in page.text and provider.logins == []
    done = browser.follow(log_in(browser, account))
    assert len(provider.logins) == 1 and stored(site, account)[1] == {"token": "new"}
    # The provider still wants to be left alone, so no check starts by itself.
    site.settle()
    assert provider.fetched == 0
    notice = part(done, "notice")
    assert "refused" in notice and "Dec 2026" in notice


def test_a_confirmation_counts_once(site: Site, browser: Browser, provider: Scripted) -> None:
    account = add_account(site)
    record(site, account, ErrorCategory.BLOCKED)
    provider.on_login = result(REJECTED)
    browser.follow(try_anyway(browser, account))
    # Something missing in the form is not an attempt.
    assert log_in(browser, account, password="").status_code == 422
    log_in(browser, account)
    assert len(provider.logins) == 1
    page = browser.get(path_of(account))
    assert "Try anyway" in page.text and "field_password" not in page.text


def test_a_confirmation_is_for_one_session_one_refusal_and_ten_minutes(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    record(site, account, ErrorCategory.BLOCKED)
    assert "field_password" in browser.follow(try_anyway(browser, account)).text
    other = site.browser()
    other.sign_in()
    assert "Try anyway" in other.get(path_of(account)).text
    site.wait(minutes=9)
    assert "field_password" in browser.get(path_of(account)).text
    site.wait(minutes=1)
    assert "Try anyway" in browser.get(path_of(account)).text
    try_anyway(browser, account)
    site.wait(minutes=1)
    record(site, account, ErrorCategory.BLOCKED)
    assert "Try anyway" in browser.get(path_of(account)).text


def test_a_confirmation_is_dropped_at_sign_out(site: Site, browser: Browser) -> None:
    account = add_account(site)
    record(site, account, ErrorCategory.BLOCKED)
    try_anyway(browser, account)
    assert len(site.app.state.signins._confirmed) == 1
    browser.post("/signout", csrf_token=csrf_in(browser.get("/")))
    assert site.app.state.signins._confirmed == {}


def test_after_six_hours_no_confirmation_is_needed(site: Site, provider: Scripted) -> None:
    account = add_account(site)
    record(site, account, ErrorCategory.RATE_LIMITED)
    site.wait(hours=5, minutes=59, seconds=59)
    browser = site.browser()
    browser.sign_in()
    assert "Try anyway" in browser.get(path_of(account)).text
    site.wait(seconds=1)
    assert log_in(browser, account).status_code == 303
    assert len(provider.logins) == 1


# How often


def test_three_sign_ins_in_fifteen_minutes(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account, other = add_account(site), add_account(site)
    # Successful, rejected, and one that sends a text message: each counts.
    for ending in ({"token": "new"}, REJECTED, CODE):
        provider.on_login = result(ending)
        page = browser.follow(log_in(browser, account))
        site.settle()
        site.wait(minutes=2)
    # Giving up on the question does not allow a new message.
    page = browser.follow(browser.post(path_of(account) + "/restart", csrf_token=csrf_in(page)))
    assert "field_password" not in page.text
    assert "3 times" in part(page, "signin") and "23 Dec 2026, 10:15" in part(page, "signin")
    log_in(browser, other)
    assert len(provider.logins) == 4
    site.wait(minutes=9)
    # Opened just in time, then the clock is corrected: the server decides, not the form.
    form = form_of(browser.get(path_of(account)), field_username="a", field_password=TYPED)
    site.wait(seconds=-1)
    page = browser.follow(browser.post(path_of(account), **form))
    assert "10:15" in part(page, "signin") and "othing was sent" in part(page, "signin")
    assert len(provider.logins) == 4
    site.wait(seconds=1)
    provider.on_login = result(REJECTED)
    log_in(browser, account)
    assert len(provider.logins) == 5
    # The oldest of the last three is now the second one.
    assert "10:17" in part(browser.get(path_of(account)), "signin")


def test_eight_sign_ins_in_a_day(site: Site, provider: Scripted) -> None:
    account = add_account(site)
    provider.on_login = result(REJECTED)
    start = site.now
    for _ in range(8):
        browser = site.browser()
        browser.sign_in()
        log_in(browser, account)
        site.wait(hours=1)
    assert len(provider.logins) == 8
    browser = site.browser()
    browser.sign_in()
    text = part(browser.get(path_of(account)), "signin")
    assert "8 times" in text and "24 Dec 2026, 10:00" in text
    site.now = start + timedelta(days=1)
    browser = site.browser()
    browser.sign_in()
    log_in(browser, account)
    assert len(provider.logins) == 9


def test_the_limit_holds_during_a_confirmed_refusal(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(error(ErrorCategory.BLOCKED))
    log_in(browser, account)
    for _ in range(2):
        try_anyway(browser, account)
        log_in(browser, account)
    assert len(provider.logins) == 3
    page = browser.follow(try_anyway(browser, account))
    assert "3 times" in part(page, "signin") and "Try anyway" not in page.text
    assert "field_password" not in page.text


def test_signing_out_does_not_lift_the_limit(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(REJECTED)
    for _ in range(3):
        log_in(browser, account)
    form = {"password": "a new long password", "password_repeat": "a new long password"}
    page = browser.get("/settings")
    browser.post("/settings", csrf_token=csrf_in(page), current_password=RIGHT, **form)
    browser.sign_in("a new long password")
    assert "field_password" not in browser.get(path_of(account)).text


def test_the_second_failure_brings_a_warning(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    warning = "may lock the account"
    provider.on_login = result(REJECTED)
    assert warning not in browser.follow(log_in(browser, account)).text
    # Wrong codes until the end are a failed sign-in as well.
    provider.on_login, provider.on_answer = result(CODE), result(REJECTED)
    assert warning not in browser.follow(log_in(browser, account)).text
    for _ in range(3):
        page = browser.follow(answer(browser, account, "1"))
    assert warning in part(page, "signin")
    site.wait(minutes=15)
    assert warning in browser.get(path_of(account)).text
    provider.on_login = result({"token": "new"})
    log_in(browser, account)
    site.settle()
    assert warning not in browser.get(path_of(account)).text
    provider.on_login = result(REJECTED)
    assert warning not in browser.follow(log_in(browser, account)).text


# Accounts and connectors that go away


def test_an_account_deleted_between_question_and_answer(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    provider.on_login = result(CODE)
    page = browser.follow(log_in(browser, account))
    path = f"/accounts/{account}/delete"
    browser.post(path, csrf_token=csrf_in(browser.get(path)), label="Digi")
    assert pending(site) == {}
    late = browser.post(path_of(account) + "/answer", **form_of(page, reply="1"))
    assert late.status_code == 404 and provider.answers == []


def test_an_account_deleted_while_an_answer_is_checked(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    async def delete_meanwhile(ctx: Context, given: Any) -> Session:
        site.repo.delete_account(account)
        return {"token": "new"}

    account = add_account(site)
    provider.on_login, provider.on_answer = result(CODE), delete_meanwhile
    log_in(browser, account)
    assert answer(browser, account, "1").status_code == 404
    assert pending(site) == {} and site.repo.list_secrets() == []


@pytest.mark.parametrize("ending", [{"token": "new"}, CODE, REJECTED])
def test_an_account_deleted_while_the_provider_answers(
    site: Site, browser: Browser, provider: Scripted, ending: Session | Challenge | Exception
) -> None:
    account = add_account(site, saved=True)

    async def delete_meanwhile(ctx: Context, given: Any) -> Session | Challenge:
        site.repo.delete_account(account)
        return await result(ending)(ctx, given)

    provider.on_login = delete_meanwhile
    assert log_in(browser, account, password="").status_code == 404
    assert pending(site) == {} and site.repo.list_secrets() == []


def test_an_account_is_not_deleted_during_a_step(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    account = add_account(site)
    held = asyncio.Event()

    async def slowly(ctx: Context, given: Any) -> Session:
        await held.wait()
        return {"token": "new"}

    provider.on_login = slowly
    page = browser.get(path_of(account))
    form = form_of(page, field_username="a", field_password=TYPED)

    async def delete_meanwhile() -> httpx.Response:
        signing_in = asyncio.create_task(browser.client.post(path_of(account), data=form))
        await provider.reached.wait()
        data = {"csrf_token": form["csrf_token"], "label": "Digi"}
        refused = await browser.client.post(f"/accounts/{account}/delete", data=data)
        held.set()
        await signing_in
        return refused

    assert "notice=account_busy" in site.run(delete_meanwhile()).headers["location"]
    assert stored(site, account)[1] == {"token": "new"}


def test_a_provider_that_is_not_offered_any_more(site: Site, browser: Browser) -> None:
    account = add_account(site, "gone")
    page = browser.get(path_of(account))
    assert page.status_code == 200 and "not available" in words(page)
    assert 'name="step"' not in page.text
    for suffix in ("", "/answer"):
        refused = browser.post(path_of(account) + suffix, csrf_token=csrf_in(page), step="x")
        assert "not available" in words(browser.follow(refused))


# Texts


def test_every_text_a_connector_names_exists() -> None:
    folder = Path(bill_collector.connectors.__file__).parent
    source = "\n".join(path.read_text("utf-8") for path in folder.glob("*.py"))
    details = set(re.findall(r'(?:ConnectorError\([\w.]+,|_unreadable\()\s*"([a-z_.]+)"', source))
    assert {"rejected", "http_status", "network_error", "not_json"} <= details
    assert details <= signin.DETAILS.keys()
    assert set(ErrorCategory) == CATEGORIES.keys()


def test_sign_ins_and_checks_share_one_limit(
    site: Site, browser: Browser, provider: Scripted
) -> None:
    # One whose checks sign in by themselves.
    provider.manifest = replace(provider.manifest, interactive_login=False)
    account = add_account(site)
    provider.on_login = result({"token": "new"})
    for _ in range(2):
        browser.follow(log_in(browser, account))
        site.settle()
    # The check that follows a sign-in uses its session and sends no password.
    assert len(provider.logins) == 2
    provider.on_login = result(error(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error"))
    # From now on a check has to sign in by itself.
    provider.expired = True
    site.run(site.services.runner.check(account))
    assert len(provider.logins) == 3
    site.run(site.services.runner.check(account))
    assert len(provider.logins) == 3
    assert site.repo.list_runs(account, 1)[0].category == ErrorCategory.LOGIN_LIMIT
    assert "3 times" in part(browser.get(path_of(account)), "signin")
    assert "field_password" not in browser.get(path_of(account)).text
