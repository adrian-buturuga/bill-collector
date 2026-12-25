"""One account over several days: the real runner, database and overview, with invented
replies and a clock of its own.
"""

import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import Protocol

import httpx
from contract import NOW

from bill_collector.attempts import Attempts
from bill_collector.connectors.base import Connector, Credentials
from bill_collector.connectors.http import restricted_client
from bill_collector.connectors.registry import Registry
from bill_collector.overview import (
    BillRow,
    Completeness,
    HouseholdOverview,
    LocationView,
    Overview,
    build_overview,
)
from bill_collector.runner import Runner
from bill_collector.storage.repo import Repo, RunOutcome
from bill_collector.vault import Vault


class Answers(Protocol):
    def handle(self, request: httpx.Request) -> httpx.Response: ...


class World:
    """One account of a provider, in the household "Home"."""

    def __init__(
        self, repo: Repo, connector: str, provider: Answers, credentials: Credentials
    ) -> None:
        self.repo = repo
        self.now = NOW
        self._provider = provider
        self.override: Callable[[httpx.Request], httpx.Response | None] = lambda request: None
        self.requests: list[httpx.Request] = []
        self.home = repo.add_household("Home").id
        self.account = repo.add_account(self.home, connector, connector).id
        self.vault = Vault(repo, bytes(range(32)), lambda: self.now)
        self.vault.store(self.account, "credentials", credentials)
        registry = Registry(enable_simulated=False, providers=[connector])
        attempts = Attempts(lambda: self.now, repo)
        self.runner = Runner(repo, self.vault, registry, lambda: self.now, attempts)

    def client(self, connector: Connector) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.override(request) or self._provider.handle(request)

        return restricted_client(connector.manifest.hosts, transport=httpx.MockTransport(handle))

    def check(self, *, days: float = 1) -> RunOutcome:
        """Some time later, one check."""
        self.now += timedelta(days=days)
        return asyncio.run(self.runner.check(self.account))

    def overview(self) -> Overview:
        return build_overview(self.repo, self.now)

    def category(self) -> str | None:
        return self.repo.list_runs(self.account, 1)[0].category

    def owed(self) -> dict[str, int]:
        total = self.overview().total
        return {
            currency: total.due_now.get(currency, 0) + total.upcoming.get(currency, 0)
            for currency in {*total.due_now, *total.upcoming}
        }

    def places(self) -> dict[str, LocationView]:
        """By the number each label starts with."""
        households: tuple[HouseholdOverview, ...] = self.overview().households
        return {
            view.label.split()[0]: view
            for household in households
            for account in household.accounts
            for view in account.locations
        }

    def bills(self) -> list[tuple[str, str]]:
        """The stored bills, by address and ID."""
        places = {item.id: item.provider_location_id for item in self.repo.list_locations()}
        return sorted(
            (places[item.location_id], item.provider_bill_id) for item in self.repo.list_bills()
        )

    def open_rows(self) -> list[BillRow]:
        return [row for household in self.overview().households for row in household.bills]

    def assert_fine(self, owed: dict[str, int]) -> None:
        """This much to pay, and nothing that calls for attention."""
        overview = self.overview()
        assert self.owed() == owed
        assert overview.completeness is Completeness.COMPLETE
        assert not overview.total.mismatch
