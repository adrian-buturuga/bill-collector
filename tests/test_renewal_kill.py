"""A process killed at any point of a renewal leaves a working session, or a clear question.

The kill is real, in a child process; see ``renewal_child``.
"""

import asyncio
import os
import subprocess
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest
from renewal_child import INTERVAL, KEY, POINTS, Connectors, connector
from sqlalchemy import text
from website import NOW

from bill_collector.attempts import Attempts
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.vault import Vault

CHILD = Path(__file__).with_name("renewal_child.py")
# Whether the stored token still works after the kill, or was spent and never saved.
WORKS = {
    "before_request": True,
    "before_answer": False,
    "before_saving": False,
    "after_saving": True,
}


def kill_at(folder: Path, point: str, operation: str) -> None:
    command = [sys.executable, str(CHILD), str(folder), point, operation]
    # The child needs the test helpers that pytest would find for itself.
    environment = {**os.environ, "PYTHONPATH": str(CHILD.parent / "web")}
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env=environment) as child:  # noqa: S603
        try:
            assert child.stdout is not None
            assert child.stdout.readline() == "here\n"
        finally:
            child.kill()
    assert child.returncode != 0


async def look(scheduler: Scheduler) -> None:
    """One look of the scheduler, and what it starts seen through."""
    stop = asyncio.Event()
    running = asyncio.create_task(scheduler.run(stop))
    await asyncio.sleep(0)
    stop.set()
    await running


@pytest.mark.parametrize("operation", ["keep_alive", "check"])
@pytest.mark.parametrize("point", POINTS)
def test_a_kill_during_a_renewal(tmp_path: Path, point: str, operation: str) -> None:
    engine = open_database(tmp_path / "data")
    repo = Repo(engine)
    account_id = repo.add_account(repo.add_household("Home").id, "simulated_paste", "V").id
    old = NOW - timedelta(hours=1)
    Vault(repo, KEY, lambda: old).store(account_id, "session", {"token": "sim.normal.1"})
    (tmp_path / "current-token").write_text("sim.normal.1")
    if operation == "keep_alive":
        # Today's check is done, so only the renewal is due.
        done = NOW - timedelta(minutes=20)
        repo.finish_run(repo.start_run(account_id, done), RunOutcome.OK, None, 0, done)
    engine.dispose()

    kill_at(tmp_path, point, operation)

    # The application starts again on the same database, a while later.
    now: datetime = NOW + INTERVAL
    engine = open_database(tmp_path / "data")
    repo = Repo(engine)
    vault = Vault(repo, KEY, lambda: now)
    again = connector(tmp_path)
    runner = Runner(repo, vault, Connectors(again), lambda: now, Attempts(lambda: now, repo))
    window = (time(6), time(9))
    scheduler = Scheduler(runner, repo, Connectors(again), lambda: now, window=window)
    runner.recover()
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA integrity_check")).scalar() == "ok"
    # The attempt is on record, without a result.
    assert runner.last_attempt(account_id) == NOW
    assert runner.answer(account_id) is None
    stored = vault.load(account_id, "session")
    assert stored is not None
    current = (tmp_path / "current-token").read_text()
    assert (stored["token"] == current) is WORKS[point]

    # A killed check is tried again a few minutes after the start.
    now += timedelta(minutes=10)
    asyncio.run(look(scheduler))
    (account,) = repo.list_accounts()
    assert again.provider.refreshes == 1
    # It was the operation that was killed which the scheduler took up again.
    assert (repo.list_runs(account_id, 1)[0].started_at == now) is (operation == "check")
    if WORKS[point]:
        assert account.state is (AccountState.OK if operation == "check" else AccountState.NEW)
        assert vault.load(account_id, "session") == {
            "token": (tmp_path / "current-token").read_text()
        }
        assert vault.load(account_id, "session") != stored
    else:
        assert account.state is AccountState.ACTION_REQUIRED
        # The owner is asked once; nothing more goes to the provider.
        now += INTERVAL
        asyncio.run(look(scheduler))
        assert again.provider.refreshes == 1
    engine.dispose()
