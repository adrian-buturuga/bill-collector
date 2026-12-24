"""PPC and Engie together through the whole application, as an owner uses it.

The real pages, scheduler, runner, database and HTTP client. Only what would leave the machine
is answered here, with invented replies, and the clock is ours.
"""

import asyncio
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime, time
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
import test_engie as engie
import test_ppc as ppc
from website import Browser, Site, csrf_in, open_site, part, words

from bill_collector.connectors import engie as engie_connector

PASSWORDS = {"ppc": ppc.PASSWORD, "engie": engie.PASSWORD}
ROMANIA = ZoneInfo("Europe/Bucharest")
# Not a minute of the window, 06:00 to 09:00, is left out; the afternoon takes the retries.
LOOKS = [time(hour, minute) for hour in range(6, 12) for minute in range(0, 60, 5)]


class Providers:
    """Both providers' side, where the network would be."""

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
        # How often each provider was sent its password.
        self.passwords: Counter[str] = Counter()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "myppc.ppcenergy.ro":
            if request.headers["soapaction"].strip('"') == ppc.LOGIN:
                self.passwords["ppc"] += 1
            return self.ppc.handle(request)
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

    def post(self, path: str, page: str = "/accounts", **data: str) -> httpx.Response:
        token = csrf_in(self.browser.get(page))
        answer = self.browser.post(path, csrf_token=token, **data)
        assert answer.status_code == 303, answer.text
        return answer

    def connect(self, household: str, connector: str, label: str) -> str:
        """Add an account and sign in to it through the pages."""
        added = self.post("/accounts", household=household, connector=connector, label=label)
        path = added.headers["location"]
        page = self.browser.get(path)
        step = page.text.split('name="step" value="')[1].split('"')[0]
        fields = {"field_username": ppc.USER, "field_password": PASSWORDS[connector]}
        self.post(path, path, step=step, **fields)
        self.site.run(self._finish_checks())
        return path.split("/")[2]

    def read(self, element: str, language: str = "en", path: str = "/") -> str:
        return part(self.browser.get(f"{path}?lang={language}"), element)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    providers = Providers()
    # Where a request would leave the machine; everything before it is the application's own.
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", providers.handle)
    with open_site(tmp_path, providers=("ppc", "engie")) as site:
        app = App(site, providers)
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


def assert_totals(app: App, home: str, parents: str, both: str) -> None:
    """What is due now, per household and in all, complete and in both languages."""
    for language, due, complete in (
        ("en", "Total due now", "Data complete"),
        ("ro", "Total de plată acum", "Date complete"),
    ):
        for element, amount in (
            ("household-home", home),
            ("household-parents", parents),
            ("totals", both),
        ):
            written = amount.replace(".", ",") if language == "ro" else amount
            assert f"{due} {written} RON {complete}" in app.read(element, language)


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
