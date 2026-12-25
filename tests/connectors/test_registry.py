"""Which providers are offered, and what becomes of an account of one that is switched off."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bill_collector.attempts import Attempts
from bill_collector.connectors import registry
from bill_collector.connectors.registry import Registry
from bill_collector.connectors.simulated import SimulatedConnector
from bill_collector.runner import ProviderOffError, Runner
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.vault import Vault

NOW = datetime(2026, 1, 15, 9, tzinfo=UTC)
CREDENTIALS = {"username": "owner", "password": "invented"}


class Example(SimulatedConnector):
    """A provider that counts as real, though its requests are answered in memory."""

    manifest = replace(SimulatedConnector.manifest, id="example")


@pytest.fixture
def example(monkeypatch: pytest.MonkeyPatch) -> Example:
    """The one real provider; the same one however often the registry is built."""
    connector = Example()
    monkeypatch.setattr(registry, "REAL", {"example": lambda: connector})
    return connector


def ids(offered: Registry) -> list[str]:
    return [connector.manifest.id for connector in offered.all()]


def test_only_the_chosen_real_providers_are_offered(example: Example) -> None:
    assert ids(Registry(enable_simulated=False, providers=["example"])) == ["example"]
    assert ids(Registry(enable_simulated=False, providers=[])) == []
    simulated = ["simulated", "simulated_sms", "simulated_codes", "simulated_paste"]
    assert ids(Registry(enable_simulated=True, providers=[])) == simulated
    both = Registry(enable_simulated=True, providers=["example"])
    assert ids(both) == ["example", *simulated]
    with pytest.raises(KeyError):
        Registry(enable_simulated=True, providers=[]).get("example")


def test_each_real_provider_is_listed_under_its_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # One that is certainly there, so that this is checked while there is no other.
    monkeypatch.setitem(registry.REAL, "example", Example)
    assert all(make().manifest.id == name for name, make in registry.REAL.items())


def test_a_switched_off_provider_is_not_contacted_and_loses_nothing(
    example: Example, tmp_path: Path
) -> None:
    engine = open_database(tmp_path)
    repo = Repo(engine)
    vault = Vault(repo, bytes(32), lambda: NOW)
    account = repo.add_account(repo.add_household("Home").id, "example", "Flat").id
    vault.store(account, "credentials", CREDENTIALS)

    def check(*providers: str) -> RunOutcome:
        offered = Registry(enable_simulated=False, providers=providers)
        return asyncio.run(
            Runner(repo, vault, offered, lambda: NOW, Attempts(lambda: NOW, repo)).check(account)
        )

    def stored() -> tuple[object, ...]:
        return (
            repo.list_locations(account),
            repo.list_bills(account),
            vault.load(account, "credentials"),
            vault.load(account, "session"),
        )

    assert check("example") is RunOutcome.OK
    kept = stored()
    assert all(kept)
    used = (example.provider.logins, example.provider.refreshes, example.provider.fetches)

    runs = repo.list_runs(account, 10)
    with pytest.raises(ProviderOffError):
        check()
    assert (example.provider.logins, example.provider.refreshes, example.provider.fetches) == used
    assert stored() == kept
    assert repo.list_runs(account, 10) == runs
    assert repo.list_accounts()[0].state is AccountState.OK

    # On again, it is checked without anyone signing in.
    assert check("example") is RunOutcome.OK
    assert vault.load(account, "credentials") == CREDENTIALS
    engine.dispose()
