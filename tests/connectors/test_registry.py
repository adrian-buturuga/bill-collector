"""Which providers are offered, and what becomes of an account of one that is switched off."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bill_collector.connectors import registry
from bill_collector.connectors.base import ErrorCategory
from bill_collector.connectors.registry import Registry
from bill_collector.connectors.simulated import SimulatedConnector
from bill_collector.runner import AccountPausedError, Runner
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
    assert ids(Registry(enable_simulated=True, providers=[])) == ["simulated", "simulated_sms"]
    both = Registry(enable_simulated=True, providers=["example"])
    assert ids(both) == ["example", "simulated", "simulated_sms"]
    with pytest.raises(KeyError):
        Registry(enable_simulated=True, providers=[]).get("example")


def test_each_real_provider_is_listed_under_its_id() -> None:
    assert all(make().manifest.id == name for name, make in registry.REAL.items())


def test_a_switched_off_provider_is_not_contacted_and_loses_nothing(
    example: Example, tmp_path: Path
) -> None:
    engine = open_database(tmp_path)
    repo = Repo(engine)
    vault = Vault(repo, bytes(32), lambda: NOW)
    account = repo.add_account(repo.add_household("Home").id, "example", "Flat", {}).id
    vault.store(account, "credentials", CREDENTIALS)

    def check(*providers: str) -> RunOutcome:
        offered = Registry(enable_simulated=False, providers=providers)
        return asyncio.run(Runner(repo, vault, offered, lambda: NOW).check(account))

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

    assert check() is RunOutcome.FAILED
    assert (example.provider.logins, example.provider.refreshes, example.provider.fetches) == used
    assert stored() == kept
    assert repo.list_runs(account, 1)[0].category == ErrorCategory.ACTION_REQUIRED
    assert repo.list_accounts()[0].state is AccountState.ACTION_REQUIRED

    # Switched on again, it waits for its owner, whose sign-in ends the waiting.
    with pytest.raises(AccountPausedError):
        check("example")
    repo.set_state(account, AccountState.OK)
    assert check("example") is RunOutcome.OK
    assert vault.load(account, "credentials") == CREDENTIALS
    engine.dispose()
