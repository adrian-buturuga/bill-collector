import asyncio
import io
import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi.routing import iter_route_contexts
from website import (
    LOCAL,
    NOW,
    RIGHT,
    RIGHT_HASH,
    SETUP_CODE,
    Browser,
    Site,
    csrf_in,
    open_site,
)
from starlette.routing import Mount

from bill_collector.logs import configure_logging
from bill_collector.storage.repo import WebSession
from bill_collector.web.auth import local_path, new_setup_token

WRONG = "wrong password"
PUBLIC = {"/healthz", "/signin", "/setup", "/static"}
UNSAFE = ("POST", "PUT", "PATCH", "DELETE")


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


@pytest.fixture
def new_site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path, admin=False) as site:
        yield site


@pytest.fixture
def browser(site: Site) -> Browser:
    return site.browser()


def fail(browser: Browser, times: int) -> None:
    for _ in range(times):
        assert browser.sign_in(WRONG).status_code == 401


def private_routes(site: Site) -> list[tuple[str, str]]:
    """Method and path of every route that is not meant for everyone."""
    found = []
    for route in iter_route_contexts(site.app.routes):
        path = route.path or ""
        if path not in PUBLIC:
            # Something without methods, such as a mount or WebSocket, needs its own thought.
            assert route.methods, f"{path} is not covered by this test"
            found += [(method, path) for method in route.methods]
    return found


# Setup


@pytest.mark.parametrize("path", ["/", "/signin", "/?household=home"])
def test_without_an_administrator_pages_lead_to_setup(new_site: Site, path: str) -> None:
    answer = new_site.browser().get(path)
    assert (answer.status_code, answer.headers["location"]) == (303, "/setup")


def test_sign_in_without_an_administrator_leads_to_setup(new_site: Site) -> None:
    answer = new_site.browser().post("/signin", password=RIGHT)
    assert (answer.status_code, answer.headers["location"]) == (303, "/setup")


def test_setup_creates_the_administrator_once(new_site: Site) -> None:
    browser = new_site.browser()
    form = csrf_in(browser.get("/setup"))
    assert browser.set_up().headers["location"] == "/signin"
    first = new_site.repo.admin_password_hash()
    assert first is not None and first.startswith("$argon2id$")
    assert browser.get("/setup").headers["location"] == "/signin"
    again = browser.post(
        "/setup",
        csrf_token=form,
        setup_token=SETUP_CODE,
        password=RIGHT,
        password_repeat=RIGHT,
    )
    assert again.status_code == 409
    assert new_site.repo.admin_password_hash() == first
    assert browser.sign_in().headers["location"] == "/"


def test_the_token_stays_used_when_the_administrator_is_removed(new_site: Site) -> None:
    new_site.browser().set_up()
    new_site.repo.delete_admin()
    assert new_site.browser().set_up().status_code == 401
    assert not new_site.repo.has_admin()


@pytest.mark.parametrize("token", ["", "wrong", SETUP_CODE[:-1], "ț"])
def test_setup_needs_the_token(new_site: Site, token: str) -> None:
    answer = new_site.browser().set_up(token)
    assert answer.status_code == 401
    assert 'aria-describedby="setup_token-error setup_token-hint"' in answer.text
    assert not new_site.repo.has_admin()


def test_wrong_setup_tokens_are_throttled(new_site: Site) -> None:
    browser = new_site.browser()
    for _ in range(5):
        assert browser.set_up("wrong").status_code == 401
    assert browser.set_up("wrong").headers["retry-after"] == "30"
    new_site.wait(seconds=30)
    assert browser.set_up("wrong").status_code == 401
    assert browser.set_up("wrong").headers["retry-after"] == "60"


def test_the_right_setup_token_is_accepted_while_wrong_ones_wait(new_site: Site) -> None:
    for _ in range(5):
        new_site.browser().set_up("wrong")
    assert new_site.browser().set_up("wrong").status_code == 429
    assert new_site.browser().set_up().status_code == 303
    assert new_site.repo.has_admin()


def test_a_token_is_dropped_at_start_if_there_is_an_administrator(site: Site) -> None:
    site.repo.delete_admin()
    assert site.browser().set_up().status_code == 401
    assert not site.repo.has_admin()


@pytest.mark.parametrize(
    ("password", "repeated", "field"),
    [
        ("eleven char", "eleven char", "password"),
        ("x" * 1025, "x" * 1025, "password"),
        (RIGHT, RIGHT + "!", "password_repeat"),
    ],
)
def test_unsuitable_passwords_are_explained(
    new_site: Site, password: str, repeated: str, field: str
) -> None:
    answer = new_site.browser().submit(
        "/setup", setup_token=SETUP_CODE, password=password, password_repeat=repeated
    )
    assert answer.status_code == 422
    assert f'id="{field}-error"' in answer.text and 'aria-invalid="true"' in answer.text
    assert password not in answer.text and SETUP_CODE not in answer.text
    assert not new_site.repo.has_admin()


@pytest.mark.parametrize("processes", [1, 2])
def test_of_two_simultaneous_setups_one_wins(new_site: Site, processes: int) -> None:
    apps = [new_site.app, new_site.app if processes == 1 else new_site.start()]
    passwords = ["first password", "second password"]

    async def set_up(client: httpx.AsyncClient, password: str) -> httpx.Response:
        page = await client.get("/setup")
        form = {"csrf_token": csrf_in(page), "setup_token": SETUP_CODE}
        both = {"password": password, "password_repeat": password}
        return await client.post("/setup", data=form | both)

    async def race() -> list[httpx.Response]:
        clients = [Browser(app, LOCAL, "192.0.2.7", new_site.loop).client for app in apps]
        return await asyncio.gather(*map(set_up, clients, passwords))

    answers = asyncio.run(race())
    statuses = [answer.status_code for answer in answers]
    assert sorted(statuses) == [303, 409]
    won = statuses.index(303)
    known = ["known_browser" in str(answer.headers) for answer in answers]
    assert known[won] and not known[1 - won]
    assert new_site.browser().sign_in(passwords[won]).status_code == 303
    assert new_site.browser().sign_in(passwords[1 - won]).status_code == 401


def test_a_setup_token_is_long_and_only_made_without_an_administrator(new_site: Site) -> None:
    first, second = new_setup_token(new_site.repo), new_setup_token(new_site.repo)
    assert first and second and first != second and len(first) >= 22
    new_site.repo.create_admin(RIGHT_HASH, NOW)
    assert new_setup_token(new_site.repo) is None


def test_letters_composed_differently_are_the_same_password(new_site: Site) -> None:
    new_site.browser().set_up(SETUP_CODE, "pa\u0306ma\u0302nt romanesc")
    assert new_site.browser().sign_in("p\u0103m\u00e2nt romanesc").status_code == 303


# Access


def test_every_private_route_refuses_anonymous_requests(site: Site, browser: Browser) -> None:
    routes = private_routes(site)
    assert ("GET", "/") in routes and ("POST", "/signout") in routes
    for method, path in routes:
        answer = browser.send(method, path)
        if method in UNSAFE:
            assert answer.status_code == 401, path
        else:
            assert answer.status_code == 303, path
            assert answer.headers["location"].startswith("/signin"), path


def test_every_private_change_needs_the_form_token(site: Site, browser: Browser) -> None:
    browser.sign_in()
    for method, path in private_routes(site):
        if method in UNSAFE:
            for data in ({}, {"csrf_token": ""}, {"csrf_token": "ț"}, {"csrf_token": "x" * 43}):
                assert browser.send(method, path, data=data).status_code == 403, path
    assert browser.get("/").status_code == 200


def test_the_only_mount_is_for_static_files(site: Site) -> None:
    mounts = [r.original_route for r in iter_route_contexts(site.app.routes)]
    assert [m.path for m in mounts if isinstance(m, Mount)] == ["/static"]


def test_the_form_token_of_another_session_is_refused(site: Site, browser: Browser) -> None:
    browser.sign_in()
    other = site.browser()
    other.sign_in()
    stolen = csrf_in(other.get("/"))
    assert browser.post("/signout", csrf_token=stolen).status_code == 403


@pytest.mark.parametrize("path", ["/signin", "/setup"])
def test_forms_without_a_session_need_their_token(tmp_path: Path, path: str) -> None:
    with open_site(tmp_path, admin=path == "/signin") as site:
        fields = {
            "setup_token": SETUP_CODE,
            "password": RIGHT,
            "password_repeat": RIGHT,
        }
        browser = site.browser()
        assert browser.post(path, **fields).status_code == 403
        form = csrf_in(browser.get(path))
        assert browser.post(path, csrf_token=form[:-1], **fields).status_code == 403
        # The token of a form belongs to the cookie of one browser.
        assert site.browser().post(path, csrf_token=form, **fields).status_code == 403
        assert browser.post(path, csrf_token=form, **fields).status_code == 303


def test_forms_open_in_two_tabs_both_work(browser: Browser) -> None:
    first = csrf_in(browser.get("/signin"))
    browser.get("/signin")
    assert browser.post("/signin", csrf_token=first, password=RIGHT).status_code == 303


# Sessions


def test_the_session_changes_at_sign_in_and_ends_at_sign_out(site: Site) -> None:
    browser = site.browser()
    form = csrf_in(browser.get("/signin"))
    browser.post("/signin", csrf_token=form, password=RIGHT)
    first = browser.cookie("session")
    browser.get("/")
    old = site.browser()
    old.client.cookies.set("bill_collector_session", first or "")
    assert old.get("/").status_code == 200

    page = csrf_in(browser.get("/"))
    # Signing in again, as from a form that was still open in another tab.
    again = site.browser()
    form = csrf_in(again.get("/signin"))
    again.client.cookies.set("bill_collector_session", first or "", domain="127.0.0.1")
    again.post("/signin", csrf_token=form, password=RIGHT)
    second = {c.value for c in again.client.cookies.jar if c.name.endswith("_session")}
    assert first and second - {first}
    assert old.get("/").status_code == 303
    assert browser.post("/signout", csrf_token=page).status_code == 401

    last = site.browser()
    last.sign_in()
    token = last.cookie("session")
    answer = last.post("/signout", csrf_token=csrf_in(last.get("/")))
    assert answer.headers["location"] == "/signin"
    assert last.cookie("session") is None
    last.client.cookies.set("bill_collector_session", token or "")
    assert last.get("/").status_code == 303


def test_only_the_hash_of_a_session_token_is_stored(tmp_path: Path) -> None:
    with open_site(tmp_path) as site:
        browser = site.browser()
        browser.sign_in()
        token = browser.cookie("session")
        assert token is not None and len(token) == 43
    stored = b"".join(path.read_bytes() for path in tmp_path.iterdir())
    assert b"web_session" in stored and token.encode() not in stored


def test_a_made_up_session_is_refused(browser: Browser) -> None:
    for value in ("x" * 43, "", "\xff"):
        header = {"cookie": f"bill_collector_session={value}".encode("latin-1")}
        assert browser.get("/", headers=header).status_code == 303


def test_an_idle_session_ends_after_twelve_hours(site: Site, browser: Browser) -> None:
    browser.sign_in()
    for _ in range(3):
        site.wait(hours=11, minutes=59)
        assert browser.get("/").status_code == 200
    site.wait(hours=12)
    assert browser.get("/").status_code == 303
    site.wait(hours=-12)
    assert browser.get("/").status_code == 303


def test_a_busy_session_ends_after_seven_days(site: Site, browser: Browser) -> None:
    browser.sign_in()
    for _ in range(27):
        site.wait(hours=6)
        assert browser.get("/").status_code == 200
    site.wait(hours=6)
    assert browser.get("/").status_code == 303


def test_a_session_from_the_future_is_refused(site: Site, browser: Browser) -> None:
    site.wait(days=365)
    browser.sign_in()
    site.wait(days=-365)
    assert browser.get("/").status_code == 303


def test_use_is_recorded_at_most_once_a_minute(site: Site, browser: Browser) -> None:
    browser.sign_in()
    auth = site.app.state.auth
    token = browser.cookie("session")

    def last_seen() -> timedelta:
        session: WebSession = auth.session(token)
        return session.last_seen_at - NOW

    site.wait(seconds=59)
    browser.get("/")
    assert last_seen() == timedelta()
    site.wait(seconds=1)
    browser.get("/")
    assert last_seen() == timedelta(minutes=1)


def test_expired_sessions_are_deleted_at_sign_in(site: Site, browser: Browser) -> None:
    browser.sign_in()
    stored = sha256((browser.cookie("session") or "").encode()).hexdigest()
    assert site.repo.get_session(stored)
    site.wait(hours=12)
    site.browser().sign_in()
    assert site.repo.get_session(stored) is None


def test_changing_the_password_ends_all_sessions(site: Site, browser: Browser) -> None:
    browser.sign_in()
    site.repo.change_admin_password(RIGHT_HASH)
    assert browser.get("/").status_code == 303


def test_no_session_if_the_password_changes_during_sign_in(
    monkeypatch: pytest.MonkeyPatch, site: Site, browser: Browser
) -> None:
    auth = site.app.state.auth
    check = auth._matches

    async def slow_check(password: str, password_hash: str) -> bool:
        matches: bool = await check(password, password_hash)
        site.repo.change_admin_password("another hash")
        return matches

    monkeypatch.setattr(auth, "_matches", slow_check)
    assert browser.sign_in().status_code == 401
    assert browser.cookie("session") is None


# Throttling


def test_the_sixth_quick_attempt_is_refused_even_with_the_right_password(
    browser: Browser,
) -> None:
    fail(browser, 5)
    answer = browser.sign_in()
    assert answer.status_code == 429
    assert answer.headers["retry-after"] == "30" and "30" in answer.text
    assert browser.cookie("session") is None


def test_waits_double_up_to_fifteen_minutes(site: Site, browser: Browser) -> None:
    fail(browser, 5)
    for seconds in (30, 60, 120, 240, 480, 900, 900):
        site.wait(seconds=seconds - 1)
        # Refused attempts do not extend the wait.
        assert [browser.sign_in().status_code for _ in range(3)] == [429] * 3
        assert browser.sign_in().headers["retry-after"] == "1"
        site.wait(seconds=1)
        fail(browser, 1)


def test_a_success_clears_the_failures(site: Site, browser: Browser) -> None:
    fail(browser, 5)
    site.wait(seconds=30)
    assert browser.sign_in().status_code == 303
    fail(site.browser(), 4)
    assert site.browser().sign_in().status_code == 303


def test_a_clock_set_back_does_not_lock_the_owner_out(site: Site, browser: Browser) -> None:
    fail(browser, 5)
    site.wait(days=-365)
    assert browser.sign_in().headers["retry-after"] == "30"
    site.wait(seconds=30)
    assert browser.sign_in().status_code == 303


def test_a_session_keeps_working_while_sign_in_is_throttled(site: Site, browser: Browser) -> None:
    browser.sign_in()
    fail(site.browser(), 5)
    assert site.browser().sign_in().status_code == 429
    assert browser.get("/").status_code == 200


def test_simultaneous_attempts_cannot_slip_past_the_throttle(site: Site) -> None:
    async def attack() -> list[int]:
        client = site.browser().client
        form = csrf_in(await client.get("/signin"))
        data = {"csrf_token": form, "password": WRONG}
        answers = await asyncio.gather(*(client.post("/signin", data=data) for _ in range(20)))
        return [answer.status_code for answer in answers]

    statuses = asyncio.run(attack())
    assert (statuses.count(401), statuses.count(429)) == (5, 15)


def test_a_password_that_is_too_long_counts_as_a_failure(site: Site, browser: Browser) -> None:
    assert browser.sign_in("x" * 1025).status_code == 401
    fail(browser, 4)
    assert browser.sign_in().status_code == 429


# Known browsers


def lock(browser: Browser) -> None:
    """Fail until the throttle that applies to this browser is locked."""
    while (status := browser.sign_in(WRONG).status_code) == 401:
        pass
    assert status == 429


def test_strangers_cannot_lock_a_known_browser_out(site: Site, browser: Browser) -> None:
    browser.sign_in()
    answer = browser.post("/signout", csrf_token=csrf_in(browser.get("/")))
    # The cookie survives, and gives nothing but the chance to type the password.
    assert "known_browser" not in answer.headers["set-cookie"]
    assert browser.cookie("known_browser")
    assert browser.get("/").status_code == 303

    lock(site.browser())
    assert browser.sign_in(WRONG).status_code == 401
    assert browser.sign_in().status_code == 303
    # Neither the failure nor the success counted for the others.
    assert site.browser().sign_in().headers["retry-after"] == "30"


def test_strangers_cannot_lock_the_owner_out_after_setup(new_site: Site) -> None:
    browser = new_site.browser()
    answer = browser.set_up()
    assert browser.cookie("session") is None
    lock(new_site.browser())
    signed_in = browser.sign_in()
    assert signed_in.status_code == 303

    def attributes(response: httpx.Response) -> list[str]:
        cookies = response.headers.get_list("set-cookie")
        return [c.partition(";")[2] for c in cookies if "known_browser=" in c]

    assert len(attributes(answer)) == 1
    assert attributes(answer) == attributes(signed_in)


@pytest.mark.parametrize(
    ("token", "password", "status"), [("wrong", RIGHT, 401), (SETUP_CODE, "too short", 422)]
)
def test_a_failed_setup_does_not_make_a_browser_known(
    new_site: Site, token: str, password: str, status: int
) -> None:
    browser = new_site.browser()
    assert browser.set_up(token, password).status_code == status
    assert browser.cookie("known_browser") is None


def test_known_browsers_share_a_throttle_of_their_own(site: Site, browser: Browser) -> None:
    other = site.browser()
    for known in (browser, other):
        known.sign_in()
    assert browser.cookie("known_browser") != other.cookie("known_browser")
    fail(browser, 5)
    assert other.sign_in().status_code == 429
    assert site.browser().sign_in().status_code == 303
    assert browser.sign_in().status_code == 429
    site.wait(seconds=30)
    assert browser.sign_in().status_code == 303


def is_known(site: Site, value: str) -> bool:
    """Whether a browser with this cookie is spared from the throttle for strangers."""
    browser = site.browser()
    browser.client.cookies.set("bill_collector_known_browser", value)
    answer = browser.sign_in()
    if answer.status_code == 303:
        return True
    # A bad cookie is not commented on in any way.
    stranger = site.browser().sign_in()
    assert (answer.status_code, stranger.status_code) == (429, 429)
    assert answer.headers.keys() == stranger.headers.keys()
    assert "known_browser" not in str(answer.headers)
    return False


def test_forged_known_browser_cookies_do_not_count(site: Site, browser: Browser) -> None:
    browser.sign_in()
    value = browser.cookie("known_browser") or ""
    name, expiry, mac = value.split(".")
    lock(site.browser())
    forged = [
        "",
        "x",
        "..",
        f"{name}.{expiry}",
        f"{name}.{expiry}.",
        f"{name}.{int(expiry) + 1}.{mac}",
        f"{'x' * len(name)}.{expiry}.{mac}",
        f"{name}.{expiry}.{'0' * 64}",
        f"{name}.{expiry}.{mac}.{mac}",
        f"{name}{expiry}..{mac}",
    ]
    for item in forged:
        assert not is_known(site, item), item
    assert is_known(site, value)


def test_a_known_browser_is_forgotten_after_180_days(site: Site, browser: Browser) -> None:
    browser.sign_in()
    first = browser.cookie("known_browser") or ""
    site.wait(days=179)
    browser.sign_in()
    renewed = browser.cookie("known_browser") or ""
    lock(site.browser())
    assert is_known(site, first)
    site.wait(days=1)
    lock(site.browser())
    assert not is_known(site, first)
    assert is_known(site, renewed)


def test_a_known_browser_from_the_future_does_not_count(site: Site, browser: Browser) -> None:
    site.wait(days=365)
    browser.sign_in()
    site.wait(days=-365)
    lock(site.browser())
    assert not is_known(site, browser.cookie("known_browser") or "")


def test_a_new_password_forgets_known_browsers(site: Site, browser: Browser) -> None:
    browser.sign_in()
    # The same password, but a new hash.
    site.repo.change_admin_password(PasswordHasher().hash(RIGHT))
    lock(site.browser())
    assert not is_known(site, browser.cookie("known_browser") or "")


class Hasher:
    """Stands in for Argon2: compares, and reports how it was used."""

    def __init__(self, during: Callable[[str], None] = lambda password: None) -> None:
        self._during = during
        self.seen: list[str] = []

    def verify(self, password_hash: str, password: str) -> bool:
        self.seen.append(password)
        self._during(password)
        if password != RIGHT:
            raise VerifyMismatchError
        return True


def test_strangers_checks_do_not_delay_a_known_browser(
    monkeypatch: pytest.MonkeyPatch, site: Site, browser: Browser
) -> None:
    browser.sign_in()
    release = threading.Event()

    def during(password: str) -> None:
        if password == WRONG:
            release.wait(10)

    monkeypatch.setattr(site.app.state.auth, "_hasher", Hasher(during))

    async def both() -> int:
        stranger = site.browser().client
        form = csrf_in(await stranger.get("/signin"))
        data = {"csrf_token": form, "password": WRONG}
        attack = [asyncio.create_task(stranger.post("/signin", data=data)) for _ in range(20)]
        await asyncio.sleep(0.05)
        browser.client.cookies.delete("bill_collector_session")
        page = await browser.client.get("/signin")
        right = {"csrf_token": csrf_in(page), "password": RIGHT}
        try:
            async with asyncio.timeout(5):
                answer = await browser.client.post("/signin", data=right)
            assert not any(task.done() for task in attack)
        finally:
            release.set()
            await asyncio.gather(*attack)
        return answer.status_code

    assert asyncio.run(both()) == 303


# Password checks


def test_password_checks_run_one_at_a_time_and_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, site: Site
) -> None:
    active, most, threads = 0, 0, set()

    def during(password: str) -> None:
        nonlocal active, most
        threads.add(threading.get_ident())
        active += 1
        most = max(most, active)
        time.sleep(0.05)
        active -= 1

    hasher = Hasher(during)
    monkeypatch.setattr(site.app.state.auth, "_hasher", hasher)

    async def attack() -> int:
        client = site.browser().client
        data = {"csrf_token": csrf_in(await client.get("/signin")), "password": WRONG}
        await asyncio.gather(*(client.post("/signin", data=data) for _ in range(4)))
        return threading.get_ident()

    loop_thread = asyncio.run(attack())
    assert len(hasher.seen) == 4
    assert most == 1
    assert loop_thread not in threads


def test_a_password_that_is_too_long_never_reaches_the_hasher(
    monkeypatch: pytest.MonkeyPatch, site: Site, browser: Browser
) -> None:
    hasher = Hasher()
    monkeypatch.setattr(site.app.state.auth, "_hasher", hasher)
    assert browser.sign_in("x" * 1025).status_code == 401
    assert hasher.seen == []
    assert browser.sign_in("x" * 1024).status_code == 401
    assert hasher.seen == ["x" * 1024]


# Redirects after sign-in


@pytest.mark.parametrize("path", ["/", "/bills?month=2026-12&household=home", "/a/b", "/%C8%9B"])
def test_local_targets_are_kept(path: str) -> None:
    assert local_path(path) == path


HOSTILE_TARGETS = pytest.mark.parametrize(
    "target",
    [
        "",
        "bills",
        "https://evil.example/",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/bills\\x",
        "/\t/evil.example",
        "/\n/evil.example",
        " //evil.example",
        "/bills\r\nSet-Cookie: x=y",
        "javascript:alert(1)",
        "/ț",
        "/" + "x" * 3000,
    ],
)


@HOSTILE_TARGETS
def test_a_signed_in_visitor_is_not_led_elsewhere_either(site: Site, target: str) -> None:
    browser = site.browser()
    browser.sign_in()
    answer = browser.get("/signin", params={"next": target})
    assert (answer.status_code, answer.headers["location"]) == (303, "/")


@HOSTILE_TARGETS
def test_other_targets_lead_home(browser: Browser, target: str) -> None:
    assert local_path(target) == "/"
    page = browser.get("/signin", params={"next": target})
    data = {"csrf_token": csrf_in(page), "password": RIGHT}
    answer = browser.send("POST", "/signin", params={"next": target}, data=data)
    assert (answer.status_code, answer.headers["location"]) == (303, "/")


def test_sign_in_returns_to_the_page_asked_for(browser: Browser) -> None:
    away = browser.get("/?household=home").headers["location"]
    assert away == "/signin?next=%2F%3Fhousehold%3Dhome"
    data = {"csrf_token": csrf_in(browser.get(away)), "password": RIGHT}
    assert browser.send("POST", away, data=data).headers["location"] == "/?household=home"
    assert browser.get(away).headers["location"] == "/?household=home"


# Logging


def test_sign_ins_are_logged_without_what_was_typed(new_site: Site) -> None:
    stream = io.StringIO()
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    configure_logging(stream=stream)
    try:
        browser = new_site.browser()
        browser.set_up("guessed-token")
        browser.set_up()
        fail(browser, 5)
        new_site.wait(seconds=30)
        browser.sign_in()
    finally:
        root.handlers, root.level = handlers, level
    lines = stream.getvalue()
    for event in (
        "setup token refused",
        "administrator created",
        "sign-in failed",
        "sign-in locked for a while",
        "sign-in succeeded",
    ):
        assert event in lines
    session = browser.cookie("session") or "none"
    for private in ("guessed-token", SETUP_CODE, WRONG, RIGHT, session):
        assert private not in lines
