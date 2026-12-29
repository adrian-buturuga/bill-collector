"""The web application with a real database, and browsers to visit it with.

Requests of one site share an event loop, so what a request starts in the background goes on
during later requests, as on a real server.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Collection, Coroutine, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import httpx
from argon2 import PasswordHasher
from fastapi import FastAPI

from bill_collector.attempts import Attempts
from bill_collector.config import Settings
from bill_collector.connectors.registry import Registry
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import Vault, generate_key
from bill_collector.web.app import Services, create_app

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
RIGHT = "correct horse battery"
RIGHT_HASH = PasswordHasher().hash(RIGHT)
SETUP_CODE = "setup-token-from-the-console"
LOCAL = "http://127.0.0.1:8080"

_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf_in(page: httpx.Response) -> str:
    match = _FIELD.search(page.text)
    assert match is not None, "the page has no form"
    return match[1]


def words(page: httpx.Response | str) -> str:
    """The text a visitor reads, on one line."""
    html = page if isinstance(page, str) else page.text
    html = re.sub(r"(?s)<head>.*?</head>", "", html)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def part(page: httpx.Response, element_id: str) -> str:
    """The text inside one element."""
    start = re.search(rf'<(\w+)[^>]*\sid="{re.escape(element_id)}"[^>]*>', page.text)
    assert start is not None, f"nothing on the page has the id {element_id}"
    depth, rest = 1, page.text[start.end() :]
    for tag in re.finditer(rf"<(/?){start[1]}\b[^>]*>", rest):
        depth += -1 if tag[1] else 1
        if depth == 0:
            return words(rest[: tag.start()])
    raise AssertionError(f"{element_id} is never closed")


class Browser:
    """Keeps cookies like a browser. Redirects are returned, not followed."""

    def __init__(self, app: FastAPI, url: str, peer: str, loop: asyncio.Runner) -> None:
        self.loop = loop
        transport = httpx.ASGITransport(app, client=(peer, 50000))
        self.client = httpx.AsyncClient(transport=transport, base_url=url)

    def send(self, method: str, path: str, **options: Any) -> httpx.Response:
        return self.loop.run(self.client.request(method, path, **options))

    def get(self, path: str, **options: Any) -> httpx.Response:
        return self.send("GET", path, **options)

    def post(self, path: str, **data: str) -> httpx.Response:
        return self.send("POST", path, data=data)

    def submit(self, path: str, **data: str) -> httpx.Response:
        """Open the page and send its form."""
        return self.post(path, csrf_token=csrf_in(self.get(path)), **data)

    def follow(self, answer: httpx.Response) -> httpx.Response:
        """The page a change leads to."""
        assert answer.status_code == 303, answer.status_code
        return self.get(answer.headers["location"])

    def sign_in(self, password: str = RIGHT) -> httpx.Response:
        """Sign in from the form, which is only shown without a session."""
        for cookie in list(self.client.cookies.jar):
            if cookie.name.endswith("_session"):
                self.client.cookies.delete(cookie.name)
        return self.submit("/signin", password=password)

    def set_up(self, token: str = SETUP_CODE, password: str = RIGHT) -> httpx.Response:
        return self.submit("/setup", setup_token=token, password=password, password_repeat=password)

    def cookie(self, purpose: str) -> str | None:
        for cookie in self.client.cookies.jar:
            if cookie.name.endswith(f"bill_collector_{purpose}"):
                return cookie.value
        return None


class Site:
    """One installation. ``now`` is its clock."""

    def __init__(
        self,
        repo: Repo,
        settings: Settings,
        loop: asyncio.Runner,
        providers: Collection[str] = (),
    ) -> None:
        """``providers`` names the real ones to offer beside the simulated ones."""
        self.now = NOW
        # The seconds that have passed, whatever the clock is set to.
        self.elapsed = 0.0
        self.providers = providers
        # How the scheduler waits between two looks.
        self.sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self.loop = loop
        self.repo = repo
        self.settings = settings
        self.app = self.start()

    def start(self) -> FastAPI:
        """Another process on the same database."""

        def clock() -> datetime:
            return self.now

        registry = Registry(enable_simulated=True, providers=self.providers)
        vault = Vault(self.repo, KEY, clock)
        runner = Runner(self.repo, vault, registry, clock, Attempts(clock, self.repo))
        window = (self.settings.window_start, self.settings.window_end)
        scheduler = Scheduler(
            runner,
            self.repo,
            registry,
            clock,
            window=window,
            sleep=lambda seconds: self.sleep(seconds),
        )
        services = Services(
            repo=self.repo,
            vault=vault,
            registry=registry,
            runner=runner,
            scheduler=scheduler,
            clock=clock,
            setup_token=SETUP_CODE,
            monotonic=lambda: self.elapsed,
        )
        self.services = services
        return create_app(self.settings, services)

    def run[T](self, work: Coroutine[Any, Any, T]) -> T:
        return self.loop.run(work)

    def settle(self) -> None:
        """Let everything in the background finish."""

        async def wait() -> None:
            while others := asyncio.all_tasks() - {asyncio.current_task()}:
                await asyncio.wait(others, timeout=5)

        self.run(wait())

    def wait(self, **time: float) -> None:
        passed = timedelta(**time)
        self.now += passed
        self.elapsed += passed.total_seconds()

    def browser(self, url: str = LOCAL, peer: str = "192.0.2.7") -> Browser:
        return Browser(self.app, url, peer, self.loop)


KEY = generate_key()


@contextmanager
def open_site(
    tmp_path: Path, *, admin: bool = True, providers: Collection[str] = (), **settings: Any
) -> Iterator[Site]:
    engine = open_database(tmp_path)
    try:
        repo = Repo(engine)
        if admin:
            repo.create_admin(RIGHT_HASH, NOW)
        with asyncio.Runner() as loop:
            yield Site(repo, Settings(data_dir=tmp_path, **settings), loop, providers)
    finally:
        engine.dispose()
