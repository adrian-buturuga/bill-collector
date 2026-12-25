"""A process killed at any point of a renewal leaves a working session, or a clear question.

The kill is real, in a child process; see ``renewal_child``.
"""

import asyncio
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from renewal_child import INTERVAL, KEY, POINTS, Connectors, connector
from sqlalchemy import text
from website import NOW

from bill_collector.attempts import Attempts
from bill_collector.runner import Refresh, Runner
from bill_collector.storage.repo import AccountState, Repo, open_database
from bill_collector.vault import Vault

CHILD = Path(__file__).with_name("renewal_child.py")
# Whether the stored token still works after the kill, or was spent and never saved.
WORKS = {
    "before_request": True,
    "before_answer": False,
    "before_saving": False,
    "after_saving": True,
}


def kill_at(folder: Path, point: str) -> None:
    command = [sys.executable, str(CHILD), str(folder), point]
    # The child needs the test helpers that pytest would find for itself.
    environment = {**os.environ, "PYTHONPATH": str(CHILD.parent / "web")}
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env=environment) as child:  # noqa: S603
        try:
            assert child.stdout is not None
            assert child.stdout.readline() == "here\n"
        finally:
            child.kill()
    assert child.returncode != 0


@pytest.mark.parametrize("point", POINTS)
def test_a_kill_during_a_renewal(tmp_path: Path, point: str) -> None:
    engine = open_database(tmp_path / "data")
    repo = Repo(engine)
    account_id = repo.add_account(repo.add_household("Home").id, "simulated_paste", "V").id
    old = NOW - timedelta(hours=1)
    Vault(repo, KEY, lambda: old).store(account_id, "session", {"token": "sim.normal.1"})
    (tmp_path / "current-token").write_text("sim.normal.1")
    engine.dispose()

    kill_at(tmp_path, point)

    # The application starts again on the same database, a while later.
    now = NOW + INTERVAL
    engine = open_database(tmp_path / "data")
    repo = Repo(engine)
    vault = Vault(repo, KEY, lambda: now)
    again = connector(tmp_path)
    runner = Runner(repo, vault, Connectors(again), lambda: now, Attempts(lambda: now, repo))
    runner.recover()
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA integrity_check")).scalar() == "ok"
    stored = vault.load(account_id, "session")
    assert stored is not None
    current = (tmp_path / "current-token").read_text()
    assert (stored["token"] == current) is WORKS[point]

    result = asyncio.run(runner.keep_alive(account_id))
    (account,) = repo.list_accounts()
    if WORKS[point]:
        assert result is Refresh.DONE
        assert account.state is AccountState.NEW
        assert vault.load(account_id, "session") == {
            "token": (tmp_path / "current-token").read_text()
        }
    else:
        assert result is Refresh.REFUSED
        assert account.state is AccountState.ACTION_REQUIRED
        # The owner is asked once; nothing more goes to the provider.
        assert asyncio.run(runner.keep_alive(account_id)) is Refresh.SKIPPED
        assert again.provider.refreshes == 1
    engine.dispose()
