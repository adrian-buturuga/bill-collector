"""A renewal in a process of its own, which is killed at a chosen point of it.

Run as ``python renewal_child.py <folder> <point> <operation>``, where the operation is
``keep_alive`` or the ``check`` that renews first: it writes a line once it has got there and
then waits to be killed. :class:`SpendingProvider` keeps its side in the folder, so that it
outlives the process.
"""

import asyncio
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from bill_collector.attempts import Attempts
from bill_collector.connectors.base import Connector
from bill_collector.connectors.registry import Registry
from bill_collector.connectors.simulated import SimulatedPasteConnector, SimulatedProvider
from bill_collector.runner import Runner
from bill_collector.storage.repo import Repo, SecretKind, open_database
from bill_collector.vault import Vault

from website import NOW

KEY = bytes(range(32))
INTERVAL = timedelta(minutes=30)
POINTS = ("before_request", "before_answer", "before_saving", "after_saving")


def stop_here() -> None:
    print("here", flush=True)
    time.sleep(60)


class SpendingProvider(SimulatedProvider):
    """As Vodafone does: a renewal hands out a new token and spends the old one."""

    def __init__(self, folder: Path, point: str | None) -> None:
        super().__init__()
        self.current = folder / "current-token"
        self.point = point

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/locations":
            return self._locations(request)
        if request.url.path != "/refresh":
            return super().handle(request)
        if self.point == "before_request":
            stop_here()
        self.refreshes += 1
        if request.headers["authorization"] != f"Bearer {self.current.read_text()}":
            return httpx.Response(401)
        token = f"sim.normal.{int(self.current.read_text().rsplit('.', 1)[1]) + 1}"
        self.current.write_text(token)
        if self.point == "before_answer":
            stop_here()
        return httpx.Response(200, json={"token": token})

    def _locations(self, request: httpx.Request) -> httpx.Response:
        """Reading spends nothing here: the answer names the token that is current."""
        if request.headers["authorization"] != f"Bearer {self.current.read_text()}":
            return httpx.Response(401)
        answer = super().handle(request).json()
        return httpx.Response(200, json={**answer, "token": self.current.read_text()})


class KillingVault(Vault):
    """Stops around the writing of a session."""

    point: str | None = None

    def store(
        self,
        account_id: str,
        kind: SecretKind,
        value: dict[str, object],
        at: datetime | None = None,
    ) -> None:
        if kind == "session" and self.point == "before_saving":
            stop_here()
        super().store(account_id, kind, value, at)
        if kind == "session" and self.point == "after_saving":
            stop_here()


class Connectors(Registry):
    def __init__(self, connector: Connector) -> None:
        super().__init__(enable_simulated=False, providers=())
        self._connectors = {connector.manifest.id: connector}


def connector(folder: Path, point: str | None = None) -> SimulatedPasteConnector:
    found = SimulatedPasteConnector()
    found.manifest = replace(found.manifest, keep_alive=INTERVAL)
    found.provider = SpendingProvider(folder, point)
    return found


def main(folder: Path, point: str, operation: str) -> None:
    repo = Repo(open_database(folder / "data"))
    vault = KillingVault(repo, KEY, lambda: NOW)
    vault.point = point
    registry = Connectors(connector(folder, point))
    runner = Runner(repo, vault, registry, lambda: NOW, Attempts(lambda: NOW, repo))
    (account,) = repo.list_accounts()
    asyncio.run(getattr(runner, operation)(account.id))


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
