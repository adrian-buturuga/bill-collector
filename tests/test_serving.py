import asyncio
import os
import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from bill_collector.config import Settings
from bill_collector.serving import (
    CannotListenError,
    StoppedUnexpectedlyError,
    StopSignals,
    serve_together,
)
from bill_collector.storage.repo import AccountState, Repo, RunOutcome, open_database
from bill_collector.vault import Vault, generate_key, read_key_file, write_key_file
from bill_collector.web.app import server_config

TIME_LIMIT = 10
RUN = "import sys; from bill_collector.cli import main; sys.exit(main(sys.argv[1:]))"

if sys.platform == "win32":
    # Only a process group of its own can be sent Ctrl+Break, and nothing else can be sent.
    NEW_GROUP = subprocess.CREATE_NEW_PROCESS_GROUP
    STOPPING = [signal.CTRL_BREAK_EVENT]
else:
    NEW_GROUP = 0
    STOPPING = [signal.SIGINT, signal.SIGTERM]


def free_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def web(scope: Any, receive: Any, send: Any) -> None:
    raise NotImplementedError


class Checks:
    """A scheduler that remembers how it was treated."""

    def __init__(self, error: Exception | None = None, *, ends: bool = False) -> None:
        self.events: list[str] = []
        self._error = error
        self._ends = ends or error is not None

    async def run(self, stop: asyncio.Event) -> None:
        self.events.append("started")
        if self._error is not None:
            raise self._error
        if not self._ends:
            await stop.wait()
            await asyncio.sleep(0.05)
        self.events.append("ended")


def serve(checks: Checks, *, port: int = 0, on_ready: Callable[[], None] | None = None) -> None:
    """Run both until a signal; by default it comes as soon as the server listens."""

    def interrupt() -> None:
        checks.events.append("ready")
        signal.raise_signal(signal.SIGTERM)

    config = uvicorn.Config(web, port=port, lifespan="off", log_config=None, ws="none")

    async def bounded() -> None:
        together = serve_together(
            config,
            checks,
            signals,
            on_ready=on_ready or interrupt,
            on_stop=lambda: checks.events.append("stopping"),
        )
        task = asyncio.create_task(together)
        # A broken stop must fail, and waiting for a cancelled one could take forever.
        done, _ = await asyncio.wait({task}, timeout=TIME_LIMIT)
        assert done, "it does not stop"
        task.result()

    with StopSignals() as signals:
        asyncio.run(bounded())


def test_a_signal_stops_both() -> None:
    before = signal.getsignal(signal.SIGTERM)
    checks = Checks()
    serve(checks)
    assert checks.events == ["ready", "started", "stopping", "ended"]
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_server_leaves_the_signals_alone() -> None:
    """Uvicorn's own handler would end the process while checks are still being recorded."""
    owners: list[object] = []

    def look() -> None:
        owners.append(getattr(signal.getsignal(signal.SIGTERM), "__self__", None))
        signal.raise_signal(signal.SIGTERM)

    serve(Checks(), on_ready=look)
    assert [type(owner) for owner in owners] == [StopSignals]


def test_a_failed_scheduler_stops_the_server(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(StoppedUnexpectedlyError):
        serve(Checks(RuntimeError("broken")), on_ready=lambda: None)
    assert "the web server or the scheduler failed" in caplog.text


def test_a_scheduler_that_just_ends_is_an_error() -> None:
    with pytest.raises(StoppedUnexpectedlyError):
        serve(Checks(ends=True), on_ready=lambda: None)


def test_a_failed_server_stops_the_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self: uvicorn.Server) -> None:
        await asyncio.sleep(0.05)
        raise RuntimeError("broken")

    monkeypatch.setattr(uvicorn.Server, "main_loop", broken)
    checks = Checks()
    with pytest.raises(StoppedUnexpectedlyError):
        serve(checks, on_ready=lambda: None)
    assert checks.events == ["started", "ended"]


def test_nothing_is_checked_if_the_port_is_taken() -> None:
    checks = Checks()
    with (
        closing(socket.create_server(("127.0.0.1", 0))) as other,
        pytest.raises(CannotListenError),
    ):
        serve(checks, port=other.getsockname()[1])
    assert checks.events == []


def test_a_signal_before_the_loop_interrupts() -> None:
    with StopSignals(), pytest.raises(KeyboardInterrupt):
        signal.raise_signal(signal.SIGTERM)


def test_a_slow_request_cannot_hold_up_the_end() -> None:
    limit = server_config(FastAPI(), Settings()).timeout_graceful_shutdown
    assert limit is not None and limit <= 10


# The real process


class Process:
    """``bill-collector serve`` as the owner starts it."""

    def __init__(self, folder: Path, code: str = RUN) -> None:
        self.folder = folder
        self.port = free_port()
        self.key = folder / "a.key"
        self.code = code
        self.environment = {
            **os.environ,
            "BILL_COLLECTOR_DATA_DIR": str(folder / "data"),
            "BILL_COLLECTOR_KEY_FILE": str(self.key),
            "BILL_COLLECTOR_PORT": str(self.port),
            "BILL_COLLECTOR_ENABLE_SIMULATED": "true",
            "BILL_COLLECTOR_PROVIDERS": "none",
            "PYTHONWARNINGS": "error",
        }
        self.output = folder / "output.txt"
        self.process: subprocess.Popen[bytes] | None = None

    def run(self, *args: str) -> tuple[int, str]:
        """Another command, to its end."""
        done = subprocess.run(
            [sys.executable, "-c", RUN, *args],
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
            check=False,
        )
        return done.returncode, done.stdout

    def start(self) -> None:
        with self.output.open("wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-c", self.code, "serve"],
                env=self.environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=NEW_GROUP,
            )

    def text(self) -> str:
        return self.output.read_text("utf-8", errors="replace")

    def wait_for(self, words: str) -> str:
        deadline = time.monotonic() + 60
        while words not in self.text():
            assert self.process is not None and self.process.poll() is None, self.text()
            assert time.monotonic() < deadline, self.text()
            time.sleep(0.05)
        return self.text()

    def stop(self, number: int) -> int:
        assert self.process is not None
        self.process.send_signal(number)
        return self.process.wait(timeout=40)


@pytest.fixture
def app(tmp_path: Path) -> Iterator[Process]:
    app = Process(tmp_path)
    write_key_file(app.key, generate_key())
    yield app
    if app.process is not None:
        with suppress(OSError):
            app.process.kill()
        app.process.wait()


@pytest.mark.parametrize("number", STOPPING)
def test_start_and_stop(app: Process, number: int) -> None:
    app.start()
    text = app.wait_for("setup token")
    url = f"http://localhost:{app.port}"
    assert f"{url}/setup" in text
    token = re.search(r"\n    (\S{32})\r?\n", app.wait_for("\n\n"))
    assert token is not None
    for host in ("localhost", "127.0.0.1"):
        assert httpx.get(f"http://127.0.0.1:{app.port}/setup", headers={"Host": host}).is_success

    # The others have to wait for it, except the backup.
    for command in (["serve"], ["rotate-key", "--new-key-file", "x"], ["reset-admin"]):
        code, told = app.run(*command)
        assert code == 2 and "already running" in told
    assert app.run("backup", "--out", str(app.folder / "copy.db"))[0] == 0

    assert app.stop(number) == 0
    text = app.text()
    assert "Stopped." in text and "Traceback" not in text
    # Shown once, and never by the logger.
    assert text.count(token[1]) == 1


def test_the_setup_token_is_only_shown_while_it_is_needed(app: Process) -> None:
    engine = open_database(app.folder / "data")
    Repo(engine).create_admin("hash", datetime.now(UTC))
    engine.dispose()
    app.start()
    text = app.wait_for("Open http://")
    assert app.stop(STOPPING[0]) == 0
    assert "setup token" not in text and "/setup" not in text


# The provider takes longer to renew the login token than the first wait allows.
SLOW = """
import asyncio, sys
from datetime import timedelta
from bill_collector import cli, scheduler
from bill_collector.connectors.base import SessionExpired
from bill_collector.connectors.simulated import SimulatedConnector

async def refresh(self, ctx, session):
    print("renewing", flush=True)
    await asyncio.sleep(4)
    return {"token": "rotated"}

async def fetch(self, ctx, session):
    raise SessionExpired

scheduler._STOP_WAIT = timedelta(seconds=1)
SimulatedConnector.refresh = refresh
SimulatedConnector.fetch = fetch
sys.exit(cli.main(sys.argv[1:]))
"""


@pytest.mark.parametrize("number", STOPPING)
def test_a_renewed_login_token_survives_the_stop(app: Process, number: int) -> None:
    def vault(repo: Repo) -> Vault:
        return Vault(repo, read_key_file(app.key), lambda: datetime.now(UTC))

    engine = open_database(app.folder / "data")
    repo = Repo(engine)
    account = repo.add_account(repo.add_household("Home").id, "simulated", "Power", {}).id
    vault(repo).store(account, "session", {"token": "old"})
    engine.dispose()
    app.code = SLOW
    app.start()
    app.wait_for("renewing")

    assert app.stop(number) == 0

    engine = open_database(app.folder / "data")
    repo = Repo(engine)
    assert vault(repo).load(account, "session") == {"token": "rotated"}
    assert [run.outcome for run in repo.list_runs(account, 5)] == [RunOutcome.INTERRUPTED]
    assert repo.list_accounts()[0].state is AccountState.NEW
    engine.dispose()


def test_a_kill_is_recovered_from(app: Process) -> None:
    """No clean stop: the lock is free again and the open check is closed."""
    app.start()
    app.wait_for("setup token")
    assert app.process is not None
    app.process.kill()
    app.process.wait()
    engine = open_database(app.folder / "data")
    repo = Repo(engine)
    account = repo.add_account(repo.add_household("Home").id, "simulated", "Power", {}).id
    repo.start_run(account, datetime.now(UTC))
    engine.dispose()
    app.start()
    app.wait_for("setup token")
    assert app.stop(STOPPING[0]) == 0
    engine = open_database(app.folder / "data")
    assert [run.outcome for run in Repo(engine).list_runs(account, 5)] == [RunOutcome.INTERRUPTED]
    engine.dispose()


def test_a_taken_port_is_explained(app: Process) -> None:
    with closing(socket.create_server(("127.0.0.1", app.port))):
        code, text = app.run("serve")
    assert code == 2
    assert "BILL_COLLECTOR_PORT" in text and "Traceback" not in text
