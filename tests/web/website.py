"""The web application with a real database, and browsers to visit it with."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from argon2 import PasswordHasher
from fastapi import FastAPI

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


class Browser:
    """Keeps cookies like a browser. Redirects are returned, not followed."""

    def __init__(self, app: FastAPI, url: str, peer: str) -> None:
        transport = httpx.ASGITransport(app, client=(peer, 50000))
        self.client = httpx.AsyncClient(transport=transport, base_url=url)

    def send(self, method: str, path: str, **options: Any) -> httpx.Response:
        return asyncio.run(self.client.request(method, path, **options))

    def get(self, path: str, **options: Any) -> httpx.Response:
        return self.send("GET", path, **options)

    def post(self, path: str, **data: str) -> httpx.Response:
        return self.send("POST", path, data=data)

    def submit(self, path: str, **data: str) -> httpx.Response:
        """Open the page and send its form."""
        return self.post(path, csrf_token=csrf_in(self.get(path)), **data)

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

    def __init__(self, repo: Repo, settings: Settings) -> None:
        self.now = NOW
        self.repo = repo
        self.settings = settings
        self.app = self.start()

    def start(self) -> FastAPI:
        """Another process on the same database."""

        def clock() -> datetime:
            return self.now

        registry = Registry(enable_simulated=True)
        vault = Vault(self.repo, KEY, clock)
        runner = Runner(self.repo, vault, registry, clock)
        window = (self.settings.window_start, self.settings.window_end)
        scheduler = Scheduler(runner, self.repo, registry, clock, window=window)
        services = Services(
            repo=self.repo,
            vault=vault,
            registry=registry,
            runner=runner,
            scheduler=scheduler,
            clock=clock,
            setup_token=SETUP_CODE,
        )
        return create_app(self.settings, services)

    def wait(self, **time: float) -> None:
        self.now += timedelta(**time)

    def browser(self, url: str = LOCAL, peer: str = "192.0.2.7") -> Browser:
        return Browser(self.app, url, peer)


KEY = generate_key()


@contextmanager
def open_site(tmp_path: Path, *, admin: bool = True, **settings: Any) -> Iterator[Site]:
    engine = open_database(tmp_path)
    try:
        repo = Repo(engine)
        if admin:
            repo.create_admin(RIGHT_HASH, NOW)
        yield Site(repo, Settings(data_dir=tmp_path, **settings))
    finally:
        engine.dispose()
