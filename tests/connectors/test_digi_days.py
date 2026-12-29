"""Digi over several days, also when Digi writes an address another way."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import several_days
from test_digi import OWED, PASSWORD, USER, Bill, Site, sign_in_fully
from contract import Harness

from bill_collector import runner as runner_module
from bill_collector.connectors.digi import DigiConnector
from bill_collector.overview import Completeness
from bill_collector.storage.repo import Repo, RunOutcome, open_database

RENAMED = "address-strada_noua_1"
PAID_NOW = replace(OWED, rest="0.00", status="Achitat&abreve;")
OWES = {"RON": 6050}


class World(several_days.World):
    """One signed-in Digi account with one open bill."""

    def __init__(self, repo: Repo) -> None:
        self.site = Site()
        super().__init__(repo, "digi", self.site, {})
        harness = Harness(DigiConnector(), self.site.handle)
        session = harness.run(
            lambda ctx: sign_in_fully(
                harness.connector, ctx, {"username": USER, "password": PASSWORD}
            )
        )
        self.vault.store(self.account, "session", session)

    def shows(self, *current: Bill, paid: tuple[Bill, ...] = ()) -> None:
        self.site.current, self.site.archived = list(current), list(paid)
        assert self.check() is RunOutcome.OK

    def nothing_owed(self) -> bool:
        return not any(self.owed().values())


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    engine = open_database(tmp_path)
    world = World(Repo(engine))
    monkeypatch.setattr(runner_module, "client_for", world.client)
    yield world
    engine.dispose()


def test_a_bill_at_an_address_written_another_way_is_owed_once(world: World) -> None:
    world.shows(OWED)
    assert world.owed() == OWES
    moved = replace(OWED, address=RENAMED)
    world.shows(moved)
    assert world.owed() == OWES
    assert world.bills() == [(RENAMED, OWED.key)]
    # The address as it was written before has nothing left, which nobody has confirmed.
    assert world.overview().completeness is Completeness.INCOMPLETE
    world.shows(paid=(replace(PAID_NOW, address=RENAMED),))
    assert world.nothing_owed()
    assert world.bills() == [(RENAMED, OWED.key)]


def as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bills stored as 76ee108 stored them: Digi's bill IDs not taken as unique."""
    old = replace(DigiConnector.manifest, unique_bill_ids=False)
    monkeypatch.setattr(DigiConnector, "manifest", old)


@pytest.mark.parametrize("address", [OWED.address, RENAMED], ids=["same key", "another key"])
def test_bills_stored_before_are_matched_after_an_upgrade(
    world: World, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    with monkeypatch.context() as earlier:
        as_before(earlier)
        world.shows(OWED)
    world.shows(replace(OWED, address=address))
    assert world.owed() == OWES
    assert world.bills() == [(address, OWED.key)]
    world.shows(paid=(replace(PAID_NOW, address=address),))
    assert world.nothing_owed()


@pytest.mark.parametrize("address", [OWED.address, RENAMED], ids=["the first", "the second"])
def test_a_bill_counted_twice_before_the_upgrade_is_counted_once(
    world: World, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    with monkeypatch.context() as earlier:
        as_before(earlier)
        world.shows(OWED)
        world.shows(replace(OWED, address=RENAMED))
        assert world.owed() == {"RON": 12100}
    world.shows(replace(OWED, address=address))
    assert world.owed() == OWES
    assert world.bills() == [(address, OWED.key)]
    world.shows(paid=(replace(PAID_NOW, address=address),))
    assert world.nothing_owed()
