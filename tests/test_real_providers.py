"""The real providers together through the whole application, as an owner uses it.

The real pages, scheduler, runner, database and HTTP client. Only what would leave the machine
is answered here, with invented replies, and the clock is ours.
"""

import asyncio
import json
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
import test_digi as digi
import test_engie as engie
import test_ppc as ppc
import test_vodafone as vodafone
from sqlalchemy.exc import OperationalError
from website import Browser, Site, csrf_in, open_site, part, words

from bill_collector.connectors import engie as engie_connector
from bill_collector.storage.repo import AccountState
from bill_collector.web import signin

PASSWORDS = {"ppc": ppc.PASSWORD, "engie": engie.PASSWORD}
ROMANIA = ZoneInfo("Europe/Bucharest")
# Not a minute of the window, 06:00 to 09:00, is left out; the afternoon takes the retries.
LOOKS = [time(hour, minute) for hour in range(6, 12) for minute in range(0, 60, 5)]
# What the browser holds after the second sign-in at Vodafone, with TV selected.
TV_PASTED = {"accessToken": "pasted-access-tv", "refreshToken": "pasted-refresh-tv"}


class Vodafone:
    """One login with two services; each sign-in in a browser is a session of its own."""

    def __init__(self) -> None:
        self.phone, self.tv = vodafone.Site(), vodafone.Site()
        self.tv.account = vodafone.OTHER
        self.tv.refresh = {TV_PASTED["refreshToken"]}
        self.tv.issued = 500  # so that no token is that of the other session
        self.outages = 0  # how many of the next renewals find the service down
        self.clock: Callable[[], datetime] = lambda: datetime.min.replace(tzinfo=ROMANIA)
        # When each renewal was asked for, for which service, and what was answered.
        self.renewals: list[tuple[datetime, str, int]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        renewal = f"{request.method} {request.url.path}" == vodafone.REFRESH
        if renewal:
            token = json.loads(request.content)["refreshToken"]
            session = self.tv if token in self.tv.refresh else self.phone
        else:
            bearer = request.headers["authorization"]
            session = self.tv if bearer == f"Bearer {self.tv.access}" else self.phone
        if renewal and self.outages:
            self.outages -= 1
            answer = httpx.Response(502)
        else:
            answer = session.handle(request)
        if renewal:
            name = "tv" if session is self.tv else "phone"
            self.renewals.append((self.clock(), name, answer.status_code))
        return answer


class Providers:
    """The providers' side, where the network would be."""

    def __init__(self) -> None:
        self.ppc = ppc.Provider()
        self.ppc.bills = {
            "551": ppc.rows(
                [
                    ppc_bill(1, "100.05", "2026-12-01", "2026-12-30"),
                    ppc_bill(3, "80.00", "2026-10-01", "2026-11-10"),
                ]
            ),
            "552": ppc.rows([ppc_bill(2, "200.00", "2026-11-01", "2026-12-10")]),
        }
        unpaid = ppc_open(1, "100.05", "2026-12-30"), ppc_open(2, "200.00", "2026-12-10")
        self.ppc.list_unpaid(*unpaid)
        self.engie = engie.Provider()
        self.engie.addresses = [engie.address(3)]
        owed = engie.invoice(
            31, invoiced_at="2026-12-01", due_date="2026-12-28", total="50.50", unpaid="50.50"
        )
        self.engie.history = {3: [owed, engie.invoice(32)]}
        self.engie.owe((8003, owed))
        # What of Engie answers 502 instead: nothing, the data, or everything.
        self.engie_down = ""
        self.digi = digi.Site()
        self.vodafone = Vodafone()
        # How often each provider was sent its password.
        self.passwords: Counter[str] = Counter()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "myppc.ppcenergy.ro":
            if request.headers["soapaction"].strip('"') == ppc.LOGIN:
                self.passwords["ppc"] += 1
            return self.ppc.handle(request)
        if request.url.host == "www.digi.ro":
            if f"{request.method} {request.url.path}" == digi.LOGIN:
                self.passwords["digi"] += 1
            return self.digi.handle(request)
        if request.url.host == "authprime.vodafone.ro":
            return self.vodafone.handle(request)
        assert request.url.host == "gwss.engie.ro"
        signing_in = request.url.path.endswith("/login")
        if signing_in:
            given = parse_qs(request.content.decode())
            self.passwords["engie"] += given["password"] == [engie.PASSWORD]
        if self.engie_down == "everything" or (self.engie_down == "data" and not signing_in):
            return httpx.Response(502)
        return self.engie.handle(request)


def ppc_bill(number: int, amount: str, issued: str, due: str) -> ppc.Row:
    return ppc.bill(number, amount=amount, date=f"{issued}T00:00", maturity=f"{due}T00:00")


def ppc_open(number: int, balance: str, due: str) -> ppc.Row:
    return ppc.document(number, balance=balance, maturity=f"{due}T00:00")


class App:
    """The running application and an owner in front of it."""

    def __init__(self, site: Site, providers: Providers) -> None:
        self.site = site
        self.providers = providers
        self.wake, self.asleep, self.stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
        site.sleep = self._sleep
        self.scheduler = site.run(self._start())
        self.browser: Browser = site.browser()
        self.browser.sign_in()

    async def _sleep(self, seconds: float) -> None:
        self.asleep.set()
        await self.wake.wait()
        self.wake.clear()

    async def _start(self) -> asyncio.Task[None]:
        return asyncio.create_task(self.site.services.scheduler.run(self.stop))

    def close(self) -> None:
        async def stop() -> None:
            self.stop.set()
            await self.scheduler

        self.site.run(stop())

    async def _finish_checks(self) -> None:
        tasks = self.site.services.scheduler._tasks
        while running := set(tasks.values()):
            await asyncio.wait(running, timeout=5)

    async def _look(self) -> None:
        """Let the scheduler look once, and what it starts finish."""
        self.asleep.clear()
        self.wake.set()
        await self.asleep.wait()
        await self._finish_checks()

    def day(self, day: int) -> Counter[str]:
        """Run the morning of a December day, and say how often each password was sent."""
        before = self.providers.passwords.copy()
        for moment in LOOKS:
            self.site.now = datetime.combine(date(2026, 12, day), moment, ROMANIA)
            self.site.run(self._look())
        self.browser.sign_in()  # the session of the day before is over
        return self.providers.passwords - before

    def night(self, day: int) -> None:
        """From noon of a December day until the next morning, a look every 10 minutes."""
        moment = datetime.combine(date(2026, 12, day), time(12), ROMANIA)
        end = moment + timedelta(hours=17, minutes=50)
        while moment <= end:
            self.site.now = moment
            self.site.run(self._look())
            moment += timedelta(minutes=10)

    def post(self, path: str, page: str = "/accounts", **data: str) -> httpx.Response:
        token = csrf_in(self.browser.get(page))
        answer = self.browser.post(path, csrf_token=token, **data)
        assert answer.status_code == 303, answer.text
        return answer

    def add(self, household: str, connector: str, label: str) -> str:
        """Add an account and return the path of its sign-in page."""
        added = self.post("/accounts", household=household, connector=connector, label=label)
        return added.headers["location"]

    def submit_step(self, path: str, to: str = "", **data: str) -> None:
        """Send the form of the sign-in page, and let the check that may follow finish."""
        page = self.browser.get(path)
        step = page.text.split('name="step" value="')[1].split('"')[0]
        self.post(path + to, path, step=step, **data)
        self.site.run(self._finish_checks())

    def connect(self, household: str, connector: str, label: str) -> str:
        """Add an account and sign in to it through the pages."""
        path = self.add(household, connector, label)
        fields = {"field_username": ppc.USER, "field_password": PASSWORDS[connector]}
        self.submit_step(path, **fields)
        return path.split("/")[2]

    def connect_digi(self, household: str) -> None:
        path = self.add(household, "digi", "Digi")
        self.submit_step(path, field_username=digi.USER, field_password=digi.PASSWORD)
        self.submit_step(path, "/answer", reply="0")  # send the code to the phone
        self.submit_step(path, "/answer", reply=digi.CODE)

    def connect_vodafone(self, household: str, label: str, copied: dict[str, str]) -> None:
        self.submit_step(
            self.add(household, "vodafone", label), "/answer", reply=json.dumps(copied)
        )

    def read(self, element: str, language: str = "en", path: str = "/") -> str:
        return part(self.browser.get(f"{path}?lang={language}"), element)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    providers = Providers()
    # Where a request would leave the machine; everything before it is the application's own.
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", providers.handle)
    with open_site(tmp_path, providers=("ppc", "engie", "digi", "vodafone")) as site:
        app = App(site, providers)
        providers.vodafone.clock = lambda: site.now
        yield app
        app.close()


def set_up(app: App) -> None:
    """Two households: PPC has one address in each, Engie its one in the first."""
    for name in ("Home", "Parents"):
        app.post("/households", name=name)
    home, parents = (item.id for item in app.site.repo.list_households())
    account = app.connect(home, "ppc", "PPC")
    app.connect(home, "engie", "Engie")
    [second] = [
        item for item in app.site.repo.list_locations(account) if item.provider_location_id == "552"
    ]
    app.post(f"/accounts/{account}/locations/{second.id}", household=parents)


def assert_totals(
    app: App, home: str, parents: str, both: str, incomplete: Collection[str] = ()
) -> None:
    """What is due now, per household and in all, in both languages.

    Complete, except where the element is named in ``incomplete``.
    """
    for language, due, complete, not_complete in (
        ("en", "Total due now", "Data complete", "Data incomplete"),
        ("ro", "Total de plată acum", "Date complete", "Date incomplete"),
    ):
        for element, amount in (
            ("household-home", home),
            ("household-parents", parents),
            ("totals", both),
        ):
            written = amount.replace(".", ",") if language == "ro" else amount
            trust = not_complete if element in incomplete else complete
            assert f"{due} {written} RON {trust}" in app.read(element, language)


ONCE = Counter(ppc=1, engie=1)


def test_two_providers_over_several_days(app: App) -> None:
    set_up(app)
    assert app.providers.passwords == ONCE
    assert app.day(24) == ONCE  # both tokens of yesterday have expired
    assert_totals(app, home="150.55", parents="200.00", both="350.55")

    # PPC no longer lists the first bill as unpaid; Engie signs in, but gives no data.
    app.providers.ppc.list_unpaid(ppc_open(2, "200.00", "2026-12-10"))
    app.providers.engie_down = "data"
    assert app.day(25) == ONCE
    assert "Paid PPC 1 Invented Street" in words(app.browser.get("/bills?lang=en"))
    assert "Plătită PPC 1 Invented Street" in words(app.browser.get("/bills?lang=ro"))
    # A day without Engie: its amounts stay, with their age, and a word about the problem.
    assert_totals(app, home="50.50", parents="200.00", both="250.50")
    assert "Last complete data: 24 Dec 2026" in app.read("household-home")
    assert "Ultimele date complete: 24 dec. 2026" in app.read("household-home", "ro")
    assert "last check had problems: Engie." in app.read("reasons")
    assert "Ultima verificare a avut probleme: Engie." in app.read("reasons", "ro")

    # After 48 hours without success the amounts are called old, and still counted.
    assert app.day(26) == ONCE
    assert "Total due now 250.50 RON Old data" in app.read("totals")
    assert "Total de plată acum 250,50 RON Date vechi" in app.read("totals", "ro")
    assert "Total due now 50.50 RON Old data" in app.read("household-home")
    assert "Total due now 200.00 RON Data complete" in app.read("household-parents")
    assert "Engie has old data, from 24 Dec 2026" in app.read("reasons")
    assert "Engie are date vechi, din 24 dec. 2026" in app.read("reasons", "ro")

    app.providers.engie_down = ""
    assert app.day(27) == ONCE
    assert_totals(app, home="50.50", parents="200.00", both="250.50")
    assert app.providers.passwords == Counter(ppc=5, engie=5)


@pytest.mark.parametrize(
    "unpaid",
    [
        # A document of no address that is known: the check does not read everything.
        ppc.rows([{"documentList": {"Row": [ppc.document(7, paymentCode="555")]}}]),
        # An error beside the empty list: the answer is not understood.
        {"Rows": "", "message": "try later"},
    ],
    ids=["partial", "format changed"],
)
def test_an_answer_that_is_not_understood_is_asked_for_twice(app: App, unpaid: ppc.Row) -> None:
    set_up(app)
    app.providers.ppc.unpaid = unpaid
    app.providers.ppc.calls.clear()
    # The session of the first of the two is still good for the second.
    assert app.day(24) == ONCE
    assert app.providers.ppc.calls.count(ppc.UNPAID) == 2


def test_no_request_leaves_for_a_host_outside_the_manifest(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_up(app)
    reached: list[str] = []
    answer = app.providers.handle

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        reached.append(request.url.host)
        return await answer(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    # A connector that asks somewhere else than it says, here with the password in hand.
    monkeypatch.setattr(engie_connector, "_URL", "https://elsewhere.invalid/myservices/v1")
    assert app.day(24) == Counter(ppc=1)
    assert set(reached) == {"myppc.ppcenergy.ro"}


def test_a_provider_that_is_down_altogether(app: App) -> None:
    set_up(app)
    app.providers.engie_down = "everything"
    # A sign-in that meets an outage is retried three times, and then left until tomorrow.
    assert app.day(24) == Counter(ppc=1, engie=4)
    home = app.read("household-home")
    assert "150.55 RON" in home and "Last complete data: 23 Dec 2026" in home
    assert "The last check had problems" in home
    app.providers.engie_down = ""
    assert app.day(25) == ONCE
    assert_totals(app, home="150.55", parents="200.00", both="350.55")


def vodafone_bill(number: str, issued: str, total: float, due: str) -> vodafone.Row:
    return vodafone.bill(number, issued, total, paymentDueDate=f"{due}T00:00:00+02:00")


def set_up_all(app: App) -> None:
    """The setup of :func:`set_up`, with Digi for the parents and the phone at Vodafone."""
    set_up(app)
    home, parents = (item.id for item in app.site.repo.list_households())
    app.providers.digi.current = [DIGI_HOUSE, DIGI_CABIN]
    phone, tv = app.providers.vodafone.phone, app.providers.vodafone.tv
    phone.bills = [
        vodafone_bill("10", "2026-11-05", 45, "2026-11-30"),
        vodafone_bill("11", "2026-12-05", 50, "2026-12-29"),
    ]
    phone.balance = 50
    tv.bills = [vodafone_bill("21", "2026-12-10", 35.25, "2026-12-30")]
    tv.balance = 35.25
    app.connect_digi(parents)
    app.connect_vodafone(home, "Phone", vodafone.PASTED)


DIGI_HOUSE = digi.Bill(
    "004", "01-12-2026", "60.50", due="29-12-2026", rest="60.50", status="Neachitat&abreve;"
)
DIGI_CABIN = digi.Bill(
    "005",
    "02-12-2026",
    "20.00",
    address=digi.CABIN,
    due="31-12-2026",
    rest="20.00",
    status="Neachitat&abreve;",
)
MISSING_TV = {
    "en": (
        "A Vodafone service ending in 3444 is not connected, or has not been read yet, "
        "so its bills are not included."
    ),
    "ro": (
        "Un serviciu Vodafone care se termină în 3444 nu este conectat sau încă nu a fost "
        "citit, așa că facturile lui nu sunt incluse."
    ),
}


def assert_missing_tv(app: App, shown: bool) -> None:
    for language, sentence in MISSING_TV.items():
        assert (sentence in words(app.browser.get(f"/?lang={language}"))) is shown


def assert_night(app: App, day: int, services: Collection[str]) -> list[tuple[datetime, str, int]]:
    """A night of keep-alives, and nothing else: no password and no request to Digi."""
    renewals, seen = app.providers.vodafone.renewals, len(app.providers.vodafone.renewals)
    passwords, asked = app.providers.passwords.copy(), len(app.providers.digi.calls)
    app.night(day)
    app.browser.sign_in()
    assert app.providers.passwords == passwords
    assert len(app.providers.digi.calls) == asked
    found = renewals[seen:]
    for name in services:
        # Every 30 minutes for almost 18 hours.
        assert sum(item[1:] == (name, 200) for item in found) >= 30
    return found


def test_four_providers_over_several_days(app: App) -> None:
    set_up_all(app)
    digi_site, sessions = app.providers.digi, app.providers.vodafone
    assert app.providers.passwords == Counter(ppc=1, engie=1, digi=1)
    assert_night(app, 23, ["phone"])

    # Day 1. TV is not connected yet, and the overview says so.
    assert app.day(24) == ONCE
    # Home: PPC 100.05 + Engie 50.50 + phone 50.00.
    # Parents: PPC 200.00 + Digi 60.50 and 20.00.
    assert_totals(app, home="200.55", parents="280.50", both="481.05")
    assert_missing_tv(app, shown=True)
    assert_night(app, 24, ["phone"])

    # Day 2. TV is added, a phone bill is issued that the balance does not have yet, and the
    # first Digi bill is paid.
    home = app.site.repo.list_households()[0].id
    app.site.now = datetime(2026, 12, 25, 5, 55, tzinfo=ROMANIA)
    app.browser.sign_in()
    app.connect_vodafone(home, "TV", TV_PASTED)
    assert_missing_tv(app, shown=False)
    sessions.phone.bills.append(vodafone_bill("12", "2026-12-25", 60, "2026-12-31"))
    paid = replace(DIGI_HOUSE, rest="0.00", status="Achitat&abreve;")
    digi_site.current, digi_site.archived = [DIGI_CABIN], [paid, *digi.PAID]
    assert app.day(25) == ONCE
    # Home: PPC 100.05 + Engie 50.50 + the 50.00 known of the phone + TV 35.25. The new phone
    # bill is 60.00 more, so this is not to be called complete.
    # Parents: PPC 200.00 + Digi 20.00.
    assert_totals(
        app, home="235.80", parents="220.00", both="455.80", incomplete=("household-home", "totals")
    )
    assert "Phone …1222" in app.read("home-unknown")
    assert "1 bill has an unknown amount." in app.read("reasons")
    assert "Paid Digi" in words(app.browser.get("/bills?lang=en"))
    assert "Plătită Digi" in words(app.browser.get("/bills?lang=ro"))

    # In the night one renewal meets an outage; the same session is renewed soon after.
    sessions.outages = 1
    found = assert_night(app, 25, ["phone", "tv"])
    [(failed_at, name, status)] = [item for item in found if item[2] != 200]
    assert status == 502
    later = [item for item in found if item[1] == name and item[0] > failed_at]
    assert later[0][2] == 200 and later[0][0] - failed_at <= timedelta(minutes=10)

    # Day 3. The balance has the new bill, and Digi's session is over.
    sessions.phone.balance = 110
    digi_site.expired = True
    assert app.day(26) == ONCE
    # Home: PPC 100.05 + Engie 50.50 + phone 50.00 and 60.00 + TV 35.25.
    # Parents: PPC 200.00 + Digi 20.00, known since the day before.
    assert_totals(app, home="295.80", parents="220.00", both="515.80")
    states = {item.label: item.state for item in app.site.repo.list_accounts()}
    assert states.pop("Digi") is AccountState.ACTION_REQUIRED
    assert set(states.values()) == {AccountState.OK}
    for language, waits, age in (
        ("en", "Digi is not checked until you sign in.", "Last complete data: 25 Dec 2026"),
        (
            "ro",
            "Digi nu este verificat până nu vă conectați.",
            "Ultimele date complete: 25 dec. 2026",
        ),
    ):
        assert waits in app.read("reasons", language)
        parents = app.read("household-parents", language)
        assert age in parents
        assert ("20,00 RON" if language == "ro" else "20.00 RON") in parents
    # Nobody asks Digi again, and so no code is sent.
    assert_night(app, 26, ["phone", "tv"])
    assert app.providers.passwords["digi"] == 1
    assert digi_site.calls.count(digi.SEND) == 1


def digi_fails_after_the_code(app: App, monkeypatch: pytest.MonkeyPatch, how: str) -> str:
    """A Digi sign-in up to the code, after which the question for the address fails."""
    app.post("/households", name="Home")
    path = app.add(app.site.repo.list_households()[0].id, "digi", "Digi")
    app.submit_step(path, field_username=digi.USER, field_password=digi.PASSWORD)
    app.submit_step(path, "/answer", reply="0")
    handle = app.providers.handle

    async def failing(transport: object, request: httpx.Request) -> httpx.Response:
        if f"{request.method} {request.url.path}" != digi.SELECT:
            return await handle(request)
        if how == "outage":
            return httpx.Response(502)
        if how == "network":
            raise httpx.ConnectError("invented", request=request)
        await asyncio.sleep(5)
        return await handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", failing)
    if how == "too slow":
        monkeypatch.setattr(signin, "TIME_LIMIT", timedelta(seconds=0.5))
    return path


@pytest.mark.parametrize("how", ["outage", "network", "too slow"])
def test_a_code_that_digi_accepted_is_not_asked_for_again(
    app: App, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    path = digi_fails_after_the_code(app, monkeypatch, how)
    app.submit_step(path, "/answer", reply=digi.CODE)
    page = app.browser.get(f"{path}?lang=en")
    text = words(page)
    assert "The code was accepted, but the next step did not work." in text
    assert "Start again when you are ready." in text
    assert 'name="reply"' not in page.text and "did not accept the code" not in text
    assert 'name="field_password"' in page.text
    assert "Codul a fost acceptat" in words(app.browser.get(f"{path}?lang=ro"))
    assert app.providers.digi.calls.count(digi.CHECK) == 1
    assert app.providers.digi.calls.count(digi.SEND) == 1


def test_an_ended_digi_session_says_why(app: App) -> None:
    app.post("/households", name="Home")
    app.connect_digi(app.site.repo.list_households()[0].id)
    app.providers.digi.expired = True
    app.day(24)
    for language, reason in (
        ("en", "There is no saved sign-in that still works."),
        ("ro", "Nu există o conectare salvată care să mai funcționeze."),
    ):
        assert reason in words(app.browser.get(f"/health?lang={language}"))


# --- a Vodafone sign-in with the wrong service ---


def phone_copy(app: App, number: int = 2) -> dict[str, str]:
    """Another copy from a browser in which the phone is selected."""
    copy = f"pasted-refresh-phone-{number}"
    app.providers.vodafone.phone.refresh.add(copy)
    return {"accessToken": f"pasted-access-phone-{number}", "refreshToken": copy}


def vodafone_home(app: App) -> str:
    app.post("/households", name="Home")
    return app.site.repo.list_households()[0].id


def accounts_by_label(app: App) -> dict[str, str]:
    return {account.label: account.id for account in app.site.repo.list_accounts()}


def kept(app: App, account: str) -> tuple[object, object, AccountState]:
    vault = app.site.services.vault
    [state] = [a.state for a in app.site.repo.list_accounts() if a.id == account]
    return vault.load(account, "credentials"), vault.load(account, "session"), state


TAKEN = {
    "en": "This service is already connected as Phone, so nothing was stored.",
    "ro": "Acest serviciu este deja conectat ca Phone, așa că nu s-a salvat nimic.",
}


def shown_on(app: App, path: str, sentences: dict[str, str]) -> None:
    for language in ("ro", "en"):
        assert sentences[language] in words(app.browser.get(f"{path}?lang={language}"))


@pytest.mark.parametrize("read", [True, False], ids=["read", "not read yet"])
def test_a_sign_in_with_a_taken_service_stores_nothing(app: App, read: bool) -> None:
    home = vodafone_home(app)
    if not read:
        app.providers.vodafone.phone.answers[vodafone.BILLS] = httpx.Response(502)
    app.connect_vodafone(home, "Phone", vodafone.PASTED)
    path = app.add(home, "vodafone", "TV")
    tv = accounts_by_label(app)["TV"]
    before = kept(app, tv)
    assert before[:2] == (None, None)
    app.submit_step(path, "/answer", reply=json.dumps(phone_copy(app)))
    assert kept(app, tv) == before
    shown_on(app, path, TAKEN)
    # The same question takes the text of the right service.
    app.submit_step(path, "/answer", reply=json.dumps(TV_PASTED))
    assert kept(app, tv)[1] is not None and kept(app, tv)[2] is AccountState.OK


@pytest.mark.parametrize("phone_connected", [True, False])
def test_a_working_account_keeps_its_session_after_a_wrong_service(
    app: App, phone_connected: bool
) -> None:
    home = vodafone_home(app)
    if phone_connected:
        app.connect_vodafone(home, "Phone", vodafone.PASTED)
    app.connect_vodafone(home, "TV", TV_PASTED)
    tv = accounts_by_label(app)["TV"]
    before = kept(app, tv)
    assert before[2] is AccountState.OK
    path = f"/accounts/{tv}/signin"
    app.submit_step(path, "/answer", reply=json.dumps(phone_copy(app)))
    assert kept(app, tv) == before
    end = "already connected as Phone" if phone_connected else "add another account for the new one"
    page = words(app.browser.get(f"{path}?lang=en"))
    assert "This account is for the service ending in 3444" in page and end in page
    assert "Nothing was stored." in page
    assert "Nu s-a salvat nimic." in words(app.browser.get(f"{path}?lang=ro"))


def test_a_sign_in_is_kept_when_the_services_cannot_be_compared(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = vodafone_home(app)

    def locked(*args: object) -> None:
        raise OperationalError("select", {}, Exception("locked"))

    monkeypatch.setattr(signin.SignIns, "_wrong_service", locked)
    app.connect_vodafone(home, "Phone", vodafone.PASTED)
    assert kept(app, accounts_by_label(app)["Phone"])[2] is AccountState.OK
