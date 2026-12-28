import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from bill_collector.attempts import Attempts
from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Field,
    Manifest,
    Reply,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.registry import Registry
from bill_collector.connectors.simulated import SimulatedConnector, SimulatedSmsConnector
from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.runner import AccountPausedError, ProviderOffError, Refresh, Runner
from bill_collector.storage.repo import (
    Account,
    AccountState,
    CheckRun,
    NotFoundError,
    Repo,
    RunOutcome,
    open_database,
)
from bill_collector.vault import Vault, VaultError

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
HIDDEN = "not-a-real-password"
STORED = {"token": "stored"}
EMPTY = Snapshot(locations=(), complete=True)
HOME = Snapshot(locations=(LocationFacts("home", "Home", ()),), complete=True)


def clock() -> datetime:
    return NOW


type Step[T] = Callable[[Context, Session], Awaitable[T]]


def returns[T](value: T) -> Step[T]:
    async def step(ctx: Context, session: Session) -> T:
        return value

    return step


def raises[T](error: BaseException) -> Step[T]:
    async def step(ctx: Context, session: Session) -> T:
        raise error

    return step


def down() -> ConnectorError:
    return ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error")


class Scripted:
    """Does what each test tells it to, one step per call, and remembers the calls."""

    def __init__(self, *, interactive: bool = False) -> None:
        self.manifest = Manifest(
            id="scripted",
            name="Scripted",
            hosts=frozenset({"scripted.invalid"}),
            fields=(Field("username", "connector.simulated.username", secret=False),),
            interactive_login=interactive,
        )
        self.calls: list[str] = []
        self.sessions: list[Session] = []
        self.clients: list[httpx.AsyncClient] = []
        self.logins: list[Step[Session | Challenge]] = [returns({"token": "from-login"})]
        self.refreshes: list[Step[Session]] = [returns({"token": "from-refresh"})]
        self.fetches: list[Step[Snapshot]] = [returns(HOME)]

    async def _run[T](self, name: str, steps: list[Step[T]], ctx: Context, session: Session) -> T:
        self.calls.append(name)
        self.sessions.append(session)
        self.clients.append(ctx.http)
        assert not ctx.http.is_closed
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        return await step(ctx, session)

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        return await self._run("login", self.logins, ctx, {})

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session:
        raise AssertionError("the runner never answers")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        return await self._run("refresh", self.refreshes, ctx, session)

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        return await self._run("fetch", self.fetches, ctx, session)


class Connectors(Registry):
    def __init__(self, *connectors: Connector) -> None:
        super().__init__(enable_simulated=False, providers=())
        self._connectors = {connector.manifest.id: connector for connector in connectors}


class World:
    def __init__(self, engine: Engine) -> None:
        self.repo = Repo(engine)
        self.vault = Vault(self.repo, bytes(range(32)), clock)
        self.simulated = SimulatedConnector()
        self.sms = SimulatedSmsConnector()
        self.scripted = Scripted()
        self.household = self.repo.add_household("Home").id
        self.now = NOW
        self.attempts = Attempts(lambda: self.now, self.repo)

    def runner(
        self,
        limit: timedelta = timedelta(minutes=5),
        grace: timedelta = timedelta(seconds=10),
        now: Callable[[], datetime] = clock,
    ) -> Runner:
        registry = Connectors(self.simulated, self.sms, self.scripted)
        return Runner(
            self.repo,
            self.vault,
            registry,
            now,
            self.attempts,
            limit=limit,
            grace=grace,
            save_waits=(timedelta(), timedelta()),
        )

    def account(
        self,
        connector: str = "scripted",
        *,
        session: Session | None = None,
        scenario: str | None = "normal",
    ) -> str:
        account_id = self.repo.add_account(self.household, connector, "Account").id
        if scenario is not None:
            self.credentials(account_id, scenario)
        if session is not None:
            self.vault.store(account_id, "session", session)
        return account_id

    def credentials(self, account_id: str, scenario: str) -> None:
        value = {"username": "demo", "password": HIDDEN, "scenario": scenario}
        self.vault.store(account_id, "credentials", value)

    def get(self, account_id: str) -> Account:
        return next(item for item in self.repo.list_accounts() if item.id == account_id)

    def state(self, account_id: str) -> AccountState:
        return self.get(account_id).state

    def session(self, account_id: str) -> Session | None:
        return self.vault.load(account_id, "session")

    def only_run(self, account_id: str) -> CheckRun:
        (run,) = self.repo.list_runs(account_id, 10)
        return run

    def check(self, account_id: str) -> RunOutcome:
        return asyncio.run(self.runner().check(account_id))

    def keep_alive(self, account_id: str) -> None:
        asyncio.run(self.runner().keep_alive(account_id))


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    engine = open_database(tmp_path / "data")
    yield World(engine)
    engine.dispose()


def assert_failed(
    world: World, account_id: str, category: ErrorCategory | None, state: AccountState
) -> None:
    run = world.only_run(account_id)
    assert (run.outcome, run.category, run.finished_at) == (RunOutcome.FAILED, category, NOW)
    assert world.state(account_id) is state


# Success and data


def test_a_normal_check_stores_the_bills(world: World) -> None:
    account_id = world.account("simulated")
    assert world.check(account_id) is RunOutcome.OK
    assert len(world.repo.list_bills(account_id)) == 4
    assert world.state(account_id) is AccountState.OK
    run = world.only_run(account_id)
    assert (run.outcome, run.category, run.bills) == (RunOutcome.OK, None, 4)
    assert world.session(account_id) is not None
    assert world.simulated.provider.logins == 1


def test_a_stored_session_is_used_without_signing_in(world: World) -> None:
    account_id = world.account("simulated", session={"token": "sim.normal.1"})
    assert world.check(account_id) is RunOutcome.OK
    assert world.simulated.provider.logins == 0


def test_down_keeps_the_old_bills(world: World) -> None:
    account_id = world.account("simulated")
    world.check(account_id)
    before = world.repo.list_bills(account_id)
    world.vault.store(account_id, "session", {"token": "sim.down.1"})
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.repo.list_bills(account_id) == before
    assert world.state(account_id) is AccountState.FAILING
    assert world.repo.list_runs(account_id, 1)[0].category == ErrorCategory.PROVIDER_UNAVAILABLE


def test_partial_stores_what_was_returned(world: World) -> None:
    account_id = world.account("simulated", scenario="partial")
    assert world.check(account_id) is RunOutcome.PARTIAL
    assert len(world.repo.list_bills(account_id)) == 4
    assert world.state(account_id) is AccountState.FAILING
    run = world.only_run(account_id)
    assert (run.outcome, run.category, run.bills) == (RunOutcome.PARTIAL, None, 4)


def test_no_locations_where_there_were_some_is_partial(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [returns(HOME), returns(EMPTY)]
    world.check(account_id)
    before = world.repo.list_locations(account_id)
    assert world.check(account_id) is RunOutcome.PARTIAL
    assert world.repo.list_locations(account_id) == before
    assert world.state(account_id) is AccountState.FAILING


def test_no_locations_on_a_new_account_is_not_a_success(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [returns(EMPTY)]
    assert world.check(account_id) is RunOutcome.PARTIAL
    assert world.state(account_id) is AccountState.FAILING


def test_duplicate_ids_store_nothing(world: World) -> None:
    account_id = world.account(session=STORED)
    twice = replace(HOME, locations=HOME.locations * 2)
    world.scripted.fetches = [returns(twice)]
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.FORMAT_CHANGED, AccountState.FAILING)
    assert world.repo.list_locations(account_id) == []


# Signing in


def test_a_wrong_password_is_tried_once_and_pauses(world: World) -> None:
    account_id = world.account("simulated", scenario="wrong_password")
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(
        world, account_id, ErrorCategory.INVALID_CREDENTIALS, AccountState.INVALID_CREDENTIALS
    )
    assert world.simulated.provider.logins == 1


@pytest.mark.parametrize("state", [AccountState.INVALID_CREDENTIALS, AccountState.ACTION_REQUIRED])
def test_a_paused_account_is_not_checked(world: World, state: AccountState) -> None:
    account_id = world.account(session=STORED)
    world.repo.set_state(account_id, state)
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    assert world.repo.list_runs(account_id, 10) == []
    assert world.scripted.calls == []
    assert world.state(account_id) is state


def test_a_waiting_check_sees_that_the_first_one_paused_the_account(world: World) -> None:
    account_id = world.account("simulated", scenario="wrong_password")

    async def both() -> tuple[RunOutcome | BaseException, RunOutcome | BaseException]:
        runner = world.runner()
        return await asyncio.gather(
            runner.check(account_id), runner.check(account_id), return_exceptions=True
        )

    first, second = asyncio.run(both())
    assert first is RunOutcome.FAILED
    assert isinstance(second, AccountPausedError)
    assert world.simulated.provider.logins == 1


def test_an_unknown_account_is_an_error(world: World) -> None:
    with pytest.raises(NotFoundError):
        world.check("nothing")


def test_an_expired_session_on_an_interactive_connector_needs_the_owner(world: World) -> None:
    account_id = world.account("simulated_sms", session={"token": "sim.expired.1"})
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.ACTION_REQUIRED, AccountState.ACTION_REQUIRED)
    assert world.sms.provider.logins == 0
    assert world.sms.provider.refreshes == 1


@pytest.mark.parametrize("connector", ["simulated", "simulated_sms"])
def test_nothing_stored_means_no_request(world: World, connector: str) -> None:
    account_id = world.account(connector, scenario=None)
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.ACTION_REQUIRED, AccountState.ACTION_REQUIRED)
    for provider in (world.simulated.provider, world.sms.provider):
        assert (provider.logins, provider.refreshes, provider.fetches) == (0, 0, 0)


def test_a_challenge_needs_the_owner(world: World) -> None:
    account_id = world.account()
    world.scripted.logins = [returns(Challenge("code", "prompt"))]
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.ACTION_REQUIRED, AccountState.ACTION_REQUIRED)
    assert world.scripted.calls == ["login"]


def test_the_login_session_is_saved_before_fetching(world: World) -> None:
    account_id = world.account()
    world.scripted.fetches = [raises(down())]
    world.check(account_id)
    assert world.session(account_id) == {"token": "from-login"}


def test_an_expired_session_is_refreshed_and_saved_before_fetching(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [raises(SessionExpired()), raises(down())]
    world.check(account_id)
    assert world.scripted.calls == ["fetch", "refresh", "fetch"]
    assert world.session(account_id) == {"token": "from-refresh"}


def test_refresh_gets_the_token_that_fetch_saved_before_failing(world: World) -> None:
    account_id = world.account(session=STORED)

    async def rotate_then_expire(ctx: Context, session: Session) -> Snapshot:
        ctx.save_session({"token": "rotated"})
        raise SessionExpired

    world.scripted.fetches = [rotate_then_expire, returns(HOME)]
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.sessions[1] == {"token": "rotated"}


@pytest.mark.parametrize("refresh_fails", [True, False])
def test_login_follows_when_refreshing_does_not_help(world: World, refresh_fails: bool) -> None:
    account_id = world.account(session=STORED)
    expired: Step[Snapshot] = raises(SessionExpired())
    if refresh_fails:

        async def refuse(ctx: Context, session: Session) -> Session:
            raise SessionExpired

        world.scripted.refreshes = [refuse]
        world.scripted.fetches = [expired, returns(HOME)]
        expected = ["fetch", "refresh", "login", "fetch"]
    else:
        world.scripted.fetches = [expired, expired, returns(HOME)]
        expected = ["fetch", "refresh", "fetch", "login", "fetch"]
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == expected


@pytest.mark.parametrize("stored", [STORED, None])
def test_one_login_and_one_refresh_at_most(world: World, stored: Session | None) -> None:
    account_id = world.account(session=stored)
    world.scripted.fetches = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.scripted.calls.count("login") == 1
    assert world.scripted.calls.count("refresh") == 1
    assert_failed(world, account_id, ErrorCategory.ACTION_REQUIRED, AccountState.ACTION_REQUIRED)


def test_a_failing_refresh_does_not_lead_to_login(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [raises(SessionExpired())]

    async def unavailable(ctx: Context, session: Session) -> Session:
        raise down()

    world.scripted.refreshes = [unavailable]
    world.check(account_id)
    assert world.scripted.calls == ["fetch", "refresh"]
    assert_failed(world, account_id, ErrorCategory.PROVIDER_UNAVAILABLE, AccountState.FAILING)


def test_a_session_saved_during_refresh_survives_a_crash(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [raises(SessionExpired())]

    async def save_then_crash(ctx: Context, session: Session) -> Session:
        ctx.save_session({"token": "rotated"})
        raise RuntimeError("crash")

    world.scripted.refreshes = [save_then_crash]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.session(account_id) == {"token": "rotated"}


# Failures


@pytest.mark.parametrize(
    "error", [RuntimeError("secret words"), KeyError("secret words"), ValueError("secret words")]
)
def test_an_unexpected_error_is_recorded_and_contained(
    world: World, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [raises(error)]

    async def run() -> None:
        runner = world.runner()
        assert await runner.check(account_id) is RunOutcome.FAILED
        assert not runner.lock(account_id).locked()

    asyncio.run(run())
    assert_failed(world, account_id, ErrorCategory.FORMAT_CHANGED, AccountState.FAILING)
    assert world.scripted.clients[-1].is_closed


@pytest.mark.parametrize("state", [AccountState.OK, AccountState.ACTION_REQUIRED])
def test_an_account_of_a_provider_that_is_off_is_left_alone(
    world: World, state: AccountState
) -> None:
    account_id = world.account("switched-off", session=STORED)
    world.repo.set_state(account_id, state)
    with pytest.raises(ProviderOffError):
        world.check(account_id)
    world.keep_alive(account_id)
    assert world.repo.list_runs(account_id, 1) == []
    assert world.state(account_id) is state
    assert world.session(account_id) == STORED
    assert world.scripted.calls == []


def test_a_vault_error_is_not_blamed_on_the_provider(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    account_id = world.account()
    world.repo.put_secret(account_id, "session", b"damaged", NOW)
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, None, AccountState.FAILING)
    assert world.scripted.calls == []
    assert "check_vault_error" in caplog.text


def test_a_check_that_takes_too_long_is_given_up(world: World) -> None:
    account_id = world.account(session=STORED)

    async def hang(ctx: Context, session: Session) -> Snapshot:
        ctx.save_session({"token": "rotated"})
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    world.scripted.fetches = [hang]
    runner = world.runner(limit=timedelta(milliseconds=50))
    assert asyncio.run(runner.check(account_id)) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.PROVIDER_UNAVAILABLE, AccountState.FAILING)
    assert world.session(account_id) == {"token": "rotated"}
    assert world.scripted.clients[-1].is_closed


def test_cancelling_records_an_interruption(world: World) -> None:
    account_id = world.account(session=STORED)

    async def run() -> None:
        started = asyncio.Event()

        async def hang(ctx: Context, session: Session) -> Snapshot:
            ctx.save_session({"token": "rotated"})
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        world.scripted.fetches = [hang]
        runner = world.runner()
        task = asyncio.create_task(runner.check(account_id))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not runner.lock(account_id).locked()

    asyncio.run(run())
    run_record = world.only_run(account_id)
    assert (run_record.outcome, run_record.finished_at) == (RunOutcome.INTERRUPTED, NOW)
    assert world.state(account_id) is AccountState.NEW
    assert world.session(account_id) == {"token": "rotated"}


def test_a_verdict_survives_cancellation_while_the_client_closes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Forgetting a rejected password would mean trying it again, towards a lockout.
    account_id = world.account("simulated", scenario="wrong_password")

    async def cancelled(client: httpx.AsyncClient, *error: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(httpx.AsyncClient, "__aexit__", cancelled)
    with pytest.raises(asyncio.CancelledError):
        world.check(account_id)
    assert world.state(account_id) is AccountState.INVALID_CREDENTIALS


def test_an_account_deleted_during_its_check(world: World) -> None:
    account_id = world.account(session=STORED)

    async def delete(ctx: Context, session: Session) -> Snapshot:
        world.repo.delete_account(account_id)
        return HOME

    world.scripted.fetches = [delete]
    assert world.check(account_id) is RunOutcome.FAILED


# Locking and recovery


def test_two_checks_of_one_account_take_turns(world: World) -> None:
    account_id = world.account(session=STORED)
    events: list[str] = []

    async def slow(ctx: Context, session: Session) -> Snapshot:
        events.append("start")
        await asyncio.sleep(0.01)
        events.append("end")
        return HOME

    world.scripted.fetches = [slow]

    async def both() -> None:
        runner = world.runner()
        await asyncio.gather(runner.check(account_id), runner.check(account_id))

    asyncio.run(both())
    assert events == ["start", "end", "start", "end"]


def test_recover_closes_a_leftover_run(world: World) -> None:
    account_id = world.account(session=STORED)
    world.repo.start_run(account_id, NOW)
    assert world.runner().recover() == 1
    assert world.only_run(account_id).outcome is RunOutcome.INTERRUPTED
    assert world.check(account_id) is RunOutcome.OK


def test_one_line_is_logged_per_check(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bill_collector")
    account_id = world.account("simulated")
    world.check(account_id)
    (line,) = [r.getMessage() for r in caplog.records if r.name.startswith("bill_collector")]
    assert line.startswith("check ")
    assert f"account={world.get(account_id).short_id}" in line
    assert "connector=simulated outcome=ok" in line
    assert "bills=4" in line
    assert HIDDEN not in caplog.text


# The guided sign-in


def test_operation_gives_a_ready_context_under_the_lock(world: World) -> None:
    account_id = world.account()
    world.repo.set_state(account_id, AccountState.ACTION_REQUIRED)

    async def run() -> httpx.AsyncClient:
        runner = world.runner()
        async with runner.operation(account_id) as (connector, ctx):
            assert connector is world.scripted
            assert runner.lock(account_id).locked()
            assert ctx.now() == NOW
            ctx.save_session({"token": "signed-in"})
            assert world.session(account_id) == {"token": "signed-in"}
        assert not runner.lock(account_id).locked()
        return ctx.http

    assert asyncio.run(run()).is_closed


# Keep-alive


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (None, Refresh.DONE),
        (SessionExpired(), Refresh.REFUSED),
        (ConnectorError(ErrorCategory.BLOCKED, "blocked"), ErrorCategory.BLOCKED),
        (TimeoutError(), ErrorCategory.PROVIDER_UNAVAILABLE),
        (RuntimeError("crash"), ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_keep_alive_says_how_it_went(
    world: World, error: Exception | None, result: Refresh | ErrorCategory
) -> None:
    account_id = world.account(session=STORED)

    async def refresh(ctx: Context, session: Session) -> Session:
        if error is not None:
            raise error
        return session

    world.scripted.refreshes = [refresh]
    assert asyncio.run(world.runner().keep_alive(account_id)) == result


def test_keep_alive_without_a_session_is_skipped(world: World) -> None:
    account_id = world.account()
    assert asyncio.run(world.runner().keep_alive(account_id)) is Refresh.SKIPPED


def test_keep_alive_only_refreshes(world: World) -> None:
    account_id = world.account(session=STORED)
    world.keep_alive(account_id)
    assert world.scripted.calls == ["refresh"]
    assert world.session(account_id) == {"token": "from-refresh"}
    assert world.repo.list_runs(account_id, 10) == []
    assert world.scripted.clients[-1].is_closed


@pytest.mark.parametrize(
    ("interactive", "state"),
    [(True, AccountState.ACTION_REQUIRED), (False, AccountState.NEW)],
)
def test_keep_alive_with_an_expired_session(
    world: World, interactive: bool, state: AccountState
) -> None:
    world.scripted = Scripted(interactive=interactive)
    account_id = world.account(session=STORED)

    async def expired(ctx: Context, session: Session) -> Session:
        raise SessionExpired

    world.scripted.refreshes = [expired]
    world.keep_alive(account_id)
    assert world.state(account_id) is state
    assert world.scripted.calls == ["refresh"]


@pytest.mark.parametrize("error", [down(), RuntimeError("secret words")])
def test_keep_alive_failures_change_nothing(
    world: World, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    account_id = world.account(session=STORED)

    async def fail(ctx: Context, session: Session) -> Session:
        raise error

    world.scripted.refreshes = [fail]
    world.keep_alive(account_id)
    assert world.state(account_id) is AccountState.NEW
    assert world.session(account_id) == STORED
    assert "keep_alive_failed" in caplog.text


@pytest.mark.parametrize("state", [AccountState.INVALID_CREDENTIALS, AccountState.ACTION_REQUIRED])
def test_keep_alive_leaves_a_paused_account_alone(world: World, state: AccountState) -> None:
    account_id = world.account(session=STORED)
    world.repo.set_state(account_id, state)
    world.keep_alive(account_id)
    assert world.scripted.calls == []


def test_keep_alive_without_a_session_does_nothing(world: World) -> None:
    account_id = world.account()
    world.keep_alive(account_id)
    assert world.scripted.calls == []


# A password is never sent again after an attempt whose result is unclear or unrecorded


class Killed(BaseException):
    """Stands for the process stopping: nothing gets to handle it."""


def broken(*args: object, **kwargs: object) -> None:
    raise OSError("disk full")


async def hang_login(ctx: Context, session: Session) -> Session:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def test_a_password_is_not_resent_when_the_result_could_not_be_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = world.account("simulated", scenario="wrong_password")
    with monkeypatch.context() as patch:
        patch.setattr(world.repo, "finish_run", broken)
        with pytest.raises(OSError):
            world.check(account_id)
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    assert world.simulated.provider.logins == 1


def test_no_login_if_the_attempt_cannot_be_written_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = world.account("simulated")
    monkeypatch.setattr(world.repo, "set_state", broken)
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.simulated.provider.logins == 0


def test_a_kill_during_login_leaves_the_account_paused(world: World) -> None:
    account_id = world.account()

    async def kill(ctx: Context, session: Session) -> Session:
        raise Killed

    world.scripted.logins = [kill]
    with pytest.raises(Killed):
        world.check(account_id)
    assert world.runner().recover() == 1
    assert world.state(account_id) is AccountState.ACTION_REQUIRED
    with pytest.raises(AccountPausedError):
        world.check(account_id)


def test_cancelling_during_login_restores_the_state(world: World) -> None:
    account_id = world.account()
    world.repo.set_state(account_id, AccountState.FAILING)
    during: list[AccountState] = []

    async def run() -> None:
        started = asyncio.Event()

        async def hang(ctx: Context, session: Session) -> Session:
            during.append(world.state(account_id))
            started.set()
            return await hang_login(ctx, session)

        world.scripted.logins = [hang]
        task = asyncio.create_task(world.runner().check(account_id))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert during == [AccountState.ACTION_REQUIRED]
    assert world.state(account_id) is AccountState.FAILING


@pytest.mark.parametrize(
    "error",
    [
        ConnectorError(ErrorCategory.FORMAT_CHANGED, "missing_fields"),
        RuntimeError("secret words"),
        SessionExpired(),
    ],
)
def test_an_unclear_login_waits_for_the_owner(world: World, error: Exception) -> None:
    account_id = world.account()

    async def fail(ctx: Context, session: Session) -> Session:
        raise error

    world.scripted.logins = [fail]
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.FORMAT_CHANGED, AccountState.ACTION_REQUIRED)
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    assert world.scripted.calls == ["login"]


def test_a_vault_error_inside_login_also_waits_for_the_owner(world: World) -> None:
    account_id = world.account()

    async def save_nonsense(ctx: Context, session: Session) -> Session:
        ctx.save_session({"token": object()})
        raise AssertionError("unreachable")

    world.scripted.logins = [save_nonsense]
    world.check(account_id)
    assert_failed(world, account_id, None, AccountState.ACTION_REQUIRED)


@pytest.mark.parametrize(
    "category",
    [ErrorCategory.RATE_LIMITED, ErrorCategory.BLOCKED, ErrorCategory.PROVIDER_UNAVAILABLE],
)
def test_a_login_the_provider_did_not_take_can_be_tried_again(
    world: World, category: ErrorCategory
) -> None:
    account_id = world.account()

    async def fail(ctx: Context, session: Session) -> Session:
        raise ConnectorError(category, "http_status")

    world.scripted.logins = [fail]
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, category, AccountState.FAILING)


def test_a_login_that_takes_too_long_can_be_tried_again(world: World) -> None:
    account_id = world.account()
    world.scripted.logins = [hang_login]
    asyncio.run(world.runner(limit=timedelta(milliseconds=50)).check(account_id))
    assert_failed(world, account_id, ErrorCategory.PROVIDER_UNAVAILABLE, AccountState.FAILING)


# Closing the run


def test_the_state_is_applied_even_if_the_run_is_already_closed(world: World) -> None:
    account_id = world.account(session=STORED)

    async def close_first(ctx: Context, session: Session) -> Snapshot:
        world.repo.interrupt_open_runs(NOW)
        return HOME

    world.scripted.fetches = [close_first]
    assert world.check(account_id) is RunOutcome.OK
    assert world.state(account_id) is AccountState.OK


def test_a_failing_write_does_not_replace_a_cancellation(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    account_id = world.account(session=STORED)

    async def cancel(ctx: Context, session: Session) -> Snapshot:
        raise asyncio.CancelledError

    world.scripted.fetches = [cancel]
    monkeypatch.setattr(world.repo, "finish_run", broken)
    with pytest.raises(asyncio.CancelledError):
        world.check(account_id)
    (record,) = [item for item in caplog.records if item.levelno == logging.ERROR]
    assert record.getMessage() == "could not record an interrupted check"


def test_cancelling_while_waiting_for_the_lock_leaves_no_trace(world: World) -> None:
    account_id = world.account(session=STORED)

    async def run() -> None:
        runner = world.runner()
        async with runner.lock(account_id):
            task = asyncio.create_task(runner.check(account_id))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert world.repo.list_runs(account_id, 10) == []
        assert await runner.check(account_id) is RunOutcome.OK

    asyncio.run(run())


# A refresh that has started is given time to finish


@pytest.mark.parametrize("operation", ["check", "keep_alive"])
@pytest.mark.parametrize("cancellations", [1, 2])
def test_a_refresh_finishing_after_cancellation_is_saved(
    world: World, operation: str, cancellations: int
) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [raises(SessionExpired())]

    async def run() -> None:
        started, answer = asyncio.Event(), asyncio.Event()

        async def slow(ctx: Context, session: Session) -> Session:
            started.set()
            await answer.wait()
            assert not ctx.http.is_closed
            return {"token": "rotated"}

        world.scripted.refreshes = [slow]
        runner = world.runner()
        task = asyncio.create_task(getattr(runner, operation)(account_id))
        await started.wait()
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0.01)
            assert not task.done()
            assert runner.lock(account_id).locked()
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not runner.lock(account_id).locked()

    asyncio.run(run())
    assert world.session(account_id) == {"token": "rotated"}


def test_a_refresh_is_not_waited_for_beyond_the_grace_period(world: World) -> None:
    account_id = world.account(session=STORED)
    stopped: list[bool] = []

    async def run() -> None:
        started = asyncio.Event()

        async def hang(ctx: Context, session: Session) -> Session:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(True)
            raise AssertionError("unreachable")

        world.scripted.refreshes = [hang]
        runner = world.runner(grace=timedelta(milliseconds=50))
        task = asyncio.create_task(runner.keep_alive(account_id))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 5)
        assert stopped == [True]

    asyncio.run(run())
    assert world.session(account_id) == STORED


# Keep-alive, continued


def test_keep_alive_has_a_time_limit(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    account_id = world.account(session=STORED)

    async def hang(ctx: Context, session: Session) -> Session:
        return await hang_login(ctx, session)

    world.scripted.refreshes = [hang]
    runner = world.runner(limit=timedelta(milliseconds=50), grace=timedelta(milliseconds=50))
    asyncio.run(runner.keep_alive(account_id))
    assert "category=provider_unavailable" in caplog.text
    assert not [item for item in caplog.records if item.exc_info]


@pytest.mark.parametrize("expired", [True, False])
def test_keep_alive_of_an_account_deleted_meanwhile(
    world: World, expired: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    world.scripted = Scripted(interactive=True)
    account_id = world.account(session=STORED)

    async def delete(ctx: Context, session: Session) -> Session:
        world.repo.delete_account(account_id)
        if expired:
            raise SessionExpired
        return {"token": "too-late"}

    world.scripted.refreshes = [delete]
    world.keep_alive(account_id)
    assert "keep_alive" not in caplog.text


def test_a_new_session_that_never_works_pauses_the_account(world: World) -> None:
    account_id = world.account()
    world.scripted.fetches = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    assert world.scripted.calls.count("login") == 1


def test_a_kill_during_fetch_after_login_does_not_pause(world: World) -> None:
    account_id = world.account()
    world.repo.set_state(account_id, AccountState.FAILING)
    world.scripted.fetches = [raises(Killed()), returns(HOME)]
    with pytest.raises(Killed):
        world.check(account_id)
    assert world.runner().recover() == 1
    assert world.state(account_id) is AccountState.FAILING
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls.count("login") == 1


def test_the_state_is_not_restored_before_the_session_is_saved(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = world.account()
    world.scripted.logins = [returns({"token": object()})]
    monkeypatch.setattr(world.repo, "finish_run", broken)
    with pytest.raises(OSError):
        world.check(account_id)
    assert world.state(account_id) is AccountState.ACTION_REQUIRED


def test_a_session_that_cannot_be_saved_after_cancellation_is_logged(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    account_id = world.account(session=STORED)

    async def run() -> None:
        started, answer = asyncio.Event(), asyncio.Event()

        async def unsavable(ctx: Context, session: Session) -> Session:
            started.set()
            await answer.wait()
            return {"token": object()}

        world.scripted.refreshes = [unsavable]
        task = asyncio.create_task(world.runner().keep_alive(account_id))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    (record,) = [item for item in caplog.records if item.levelno == logging.ERROR]
    assert record.getMessage() == "a refresh that outlived a cancellation failed"
    assert record.exc_info and record.exc_info[0] is VaultError


# The login limit


def made(world: World, account_id: str, count: int, apart: timedelta) -> None:
    """Sign-ins somebody else made, such as the owner on the sign-in page."""
    for _ in range(count):
        world.attempts.add(account_id)
        world.now += apart


@pytest.mark.parametrize(("count", "apart"), [(3, timedelta(minutes=1)), (8, timedelta(hours=1))])
@pytest.mark.parametrize("state", [AccountState.NEW, AccountState.OK, AccountState.FAILING])
def test_a_check_beyond_the_login_limit_sends_nothing(
    world: World, count: int, apart: timedelta, state: AccountState
) -> None:
    account_id = world.account()
    world.repo.set_state(account_id, state)
    made(world, account_id, count, apart)
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.LOGIN_LIMIT, state)
    assert world.scripted.calls == []


def test_the_logins_of_checks_count(world: World) -> None:
    account_id = world.account()
    world.scripted.logins = [raises(down())]
    for _ in range(5):
        world.check(account_id)
    assert world.scripted.calls == ["login"] * 3
    assert world.repo.list_runs(account_id, 1)[0].category == ErrorCategory.LOGIN_LIMIT
    for _ in range(20):
        world.now += timedelta(minutes=15)
        world.check(account_id)
    assert world.scripted.calls == ["login"] * 8


def test_a_check_with_a_working_session_is_not_limited(world: World) -> None:
    account_id = world.account(session=STORED)
    made(world, account_id, 8, timedelta(0))
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["fetch"]


def test_a_new_login_after_an_expired_session_is_limited(world: World) -> None:
    account_id = world.account(session=STORED)
    world.repo.set_state(account_id, AccountState.OK)
    made(world, account_id, 3, timedelta(0))
    world.scripted.fetches = [raises(SessionExpired())]
    world.scripted.refreshes = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, ErrorCategory.LOGIN_LIMIT, AccountState.OK)
    assert "login" not in world.scripted.calls


def test_a_login_is_counted_before_the_password_is_sent(world: World) -> None:
    """A process killed while the provider answers has counted it."""
    account_id = world.account()
    made(world, account_id, 2, timedelta(0))
    seen: list[object] = []

    async def step(ctx: Context, session: Session) -> Session:
        seen.append(Attempts(lambda: world.now, world.repo).limit(account_id))
        return {"token": "new"}

    world.scripted.logins = [step]
    assert world.check(account_id) is RunOutcome.OK
    assert seen[0] is not None


@pytest.mark.parametrize("session", [None, STORED])
def test_a_login_that_cannot_be_counted_is_not_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, session: Session | None
) -> None:
    account_id = world.account(session=session)
    world.repo.set_state(account_id, AccountState.OK)
    world.scripted.fetches = [raises(SessionExpired())]
    world.scripted.refreshes = [raises(SessionExpired())]

    def refuse(*args: object, **kwargs: object) -> None:
        raise OperationalError("INSERT", {}, Exception("disk full"))

    monkeypatch.setattr(world.repo, "add_login_attempt", refuse)
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, None, AccountState.FAILING)
    assert "login" not in world.scripted.calls


@pytest.mark.parametrize("ending", [down(), RuntimeError("no"), TimeoutError()])
def test_failed_logins_of_checks_warn_and_a_success_clears(world: World, ending: Exception) -> None:
    account_id = world.account()
    for _ in range(2):
        world.repo.set_state(account_id, AccountState.OK)
        world.scripted.logins = [raises(ending)]
        world.check(account_id)
    assert world.attempts.is_risky(account_id)
    world.repo.set_state(account_id, AccountState.OK)
    world.scripted.logins = [returns({"token": "new"})]
    assert world.check(account_id) is RunOutcome.OK
    assert not world.attempts.is_risky(account_id)


@pytest.mark.parametrize("step", ["login", "fetch", "refresh"])
def test_a_connector_may_not_raise_the_login_limit(world: World, step: str) -> None:
    account_id = world.account(session=None if step == "login" else STORED)
    error = ConnectorError(ErrorCategory.LOGIN_LIMIT, "network_error")
    world.scripted.logins = [raises(error)]
    world.scripted.fetches = [raises(SessionExpired() if step == "refresh" else error)]
    world.scripted.refreshes = [raises(error)]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.only_run(account_id).category == ErrorCategory.FORMAT_CHANGED


def test_a_keep_alive_reports_no_login_limit_either(world: World) -> None:
    account_id = world.account(session=STORED)
    world.scripted.refreshes = [raises(ConnectorError(ErrorCategory.LOGIN_LIMIT, "network_error"))]
    assert asyncio.run(world.runner().keep_alive(account_id)) is ErrorCategory.FORMAT_CHANGED


# A session that cannot be kept


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (VaultError("no key"), None),
        (OperationalError("insert", {}, Exception("disk full")), None),
    ],
)
def test_a_session_that_cannot_be_saved_after_a_login_waits_for_the_owner(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception, category: ErrorCategory | None
) -> None:
    account_id = world.account()
    store = world.vault.store

    def refuse_sessions(owner: str, kind: str, value: dict[str, object]) -> None:
        if kind == "session":
            raise error
        store(owner, "credentials", value)

    monkeypatch.setattr(world.vault, "store", refuse_sessions)
    assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, category, AccountState.ACTION_REQUIRED)
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    assert world.scripted.calls == ["login"]


def test_cancelling_after_the_session_is_saved_does_not_pause(world: World) -> None:
    account_id = world.account()
    world.repo.set_state(account_id, AccountState.FAILING)
    world.scripted.fetches = [raises(asyncio.CancelledError())]
    with pytest.raises(asyncio.CancelledError):
        world.check(account_id)
    assert world.state(account_id) is AccountState.FAILING
    assert world.session(account_id) == {"token": "from-login"}


# A fault of our own database is not the provider's


def locked(*args: object, **kwargs: object) -> None:
    raise OperationalError("insert", {}, Exception("database is locked"))


@pytest.mark.parametrize("step", ["read the session", "save during the fetch", "store the bills"])
def test_a_database_fault_during_a_check_is_not_a_changed_answer(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    account_id = world.account(session=STORED)

    async def saving(ctx: Context, session: Session) -> Snapshot:
        ctx.save_session({"token": "renewed"})
        return answer()

    world.scripted.fetches = [saving if step == "save during the fetch" else returns(answer())]
    target, name = {
        "read the session": (world.vault, "load"),
        "save during the fetch": (world.repo, "put_secret"),
        "store the bills": (world.repo, "save_locations"),
    }[step]
    monkeypatch.setattr(target, name, locked)
    with caplog.at_level(logging.INFO):
        assert world.check(account_id) is RunOutcome.FAILED
    assert_failed(world, account_id, None, AccountState.FAILING)
    assert "check_save_error" in events(caplog)


# What one answer may hold


def bill(index: int = 1, **changes: Any) -> BillFacts:
    money = Money(100, "RON")
    facts = BillFacts(f"b{index}", f"N{index}", None, None, money, money)
    return replace(facts, **changes)


def answer(places: int = 1, bills: int = 0) -> Snapshot:
    """This many addresses, with the bills spread over them."""
    return Snapshot(
        locations=tuple(
            LocationFacts(f"a{place}", "Street", tuple(map(bill, range(place, bills, places))))
            for place in range(places)
        ),
        complete=True,
    )


def one(location: LocationFacts) -> Snapshot:
    return Snapshot(locations=(location,), complete=True)


@pytest.mark.parametrize(("places", "bills"), [(200, 0), (1, 2000), (200, 2000)])
def test_the_largest_answer_that_is_stored(world: World, places: int, bills: int) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [returns(answer(places, bills))]
    assert world.check(account_id) is RunOutcome.OK
    assert len(world.repo.list_locations(account_id)) == places
    assert len(world.repo.list_bills(account_id)) == bills


HOUSE = LocationFacts("home", "Home", (bill(),))
TOO_MUCH = {
    "addresses": answer(201),
    "bills": answer(1, 2001),
    "bills in all": answer(3, 2001),
    "a label with a lone surrogate": one(replace(HOUSE, label="Home \ud800")),
    "a label with a NUL": one(replace(HOUSE, label="Home\x00")),
    "an address ID with a NUL": one(replace(HOUSE, provider_location_id="a\x00")),
    "a bill ID with a surrogate": one(replace(HOUSE, bills=(bill(provider_bill_id="\udfff"),))),
    "a number with a surrogate": one(replace(HOUSE, bills=(bill(number="\udc00"),))),
    "a status with a NUL": one(replace(HOUSE, bills=(bill(provider_status="a\x00"),))),
}


@pytest.mark.parametrize("what", TOO_MUCH)
def test_an_answer_that_is_not_to_be_stored(
    world: World, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    account_id = world.account(session=STORED)
    world.scripted.fetches = [returns(HOME), returns(TOO_MUCH[what])]
    world.check(account_id)
    before = world.repo.list_locations(account_id), world.repo.list_bills(account_id)
    assert world.check(account_id) is RunOutcome.FAILED
    assert (world.repo.list_locations(account_id), world.repo.list_bills(account_id)) == before
    assert world.repo.list_runs(account_id, 1)[0].category == ErrorCategory.FORMAT_CHANGED
    assert world.state(account_id) is AccountState.FAILING
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


# A session that is kept alive

INTERVAL = timedelta(minutes=30)


def kept(world: World, *, age: timedelta = timedelta(hours=1), interactive: bool = True) -> str:
    """An account of a connector that declares a keep-alive, with a session of this age."""
    world.scripted = Scripted(interactive=interactive)
    world.scripted.manifest = replace(world.scripted.manifest, keep_alive=INTERVAL)
    account_id = world.account()
    Vault(world.repo, bytes(range(32)), lambda: NOW - age).store(account_id, "session", STORED)
    return account_id


def test_a_check_renews_an_old_session_first_and_saves_it(world: World) -> None:
    account_id = kept(world)

    async def fetch(ctx: Context, session: Session) -> Snapshot:
        assert world.session(account_id) == {"token": "from-refresh"}
        return HOME

    world.scripted.fetches = [fetch]
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["refresh", "fetch"]


def test_a_check_uses_a_young_session_as_it_is(world: World) -> None:
    account_id = kept(world, age=INTERVAL - timedelta(seconds=1))
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["fetch"]


def test_a_check_renews_nothing_first_without_a_keep_alive(world: World) -> None:
    account_id = world.account()
    Vault(world.repo, bytes(range(32)), lambda: NOW - timedelta(days=9)).store(
        account_id, "session", STORED
    )
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["fetch"]


def test_a_refused_renewal_ends_the_check_and_leaves_the_bills(world: World) -> None:
    account_id = kept(world, age=timedelta())
    bills = Snapshot(locations=(LocationFacts("home", "Home", (bill(),)),), complete=True)
    world.scripted.fetches = [returns(bills)]
    world.check(account_id)
    before = world.repo.list_bills(account_id)
    Vault(world.repo, bytes(range(32)), lambda: NOW - INTERVAL).store(account_id, "session", STORED)
    world.scripted.calls.clear()
    world.scripted.refreshes = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.scripted.calls == ["refresh"]
    run = world.repo.list_runs(account_id, 10)[0]
    assert run.category == ErrorCategory.ACTION_REQUIRED
    assert world.state(account_id) is AccountState.ACTION_REQUIRED
    assert world.repo.list_bills(account_id) == before
    with pytest.raises(AccountPausedError):
        world.check(account_id)
    world.keep_alive(account_id)
    assert world.scripted.calls == ["refresh"]


def test_a_check_whose_renewal_meets_an_outage_fails_like_any_other(world: World) -> None:
    account_id = kept(world)
    world.scripted.refreshes = [raises(down())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.scripted.calls == ["refresh"]
    assert_failed(world, account_id, ErrorCategory.PROVIDER_UNAVAILABLE, AccountState.FAILING)
    assert world.session(account_id) == STORED


def test_a_check_does_not_renew_twice(world: World) -> None:
    account_id = kept(world)
    world.scripted.fetches = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.scripted.calls == ["refresh", "fetch"]
    assert world.state(account_id) is AccountState.ACTION_REQUIRED


def events(caplog: pytest.LogCaptureFixture) -> list[str]:
    records = [r for r in caplog.records if r.name == "bill_collector.events"]
    return [record.getMessage().split()[0] for record in records]


def test_a_day_of_renewals_writes_one_line_and_no_check_run(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    account_id = kept(world)
    runner = Runner(
        world.repo, world.vault, Connectors(world.scripted), lambda: world.now, world.attempts
    )

    def renew(times: int) -> list[str]:
        caplog.clear()
        for _ in range(times):
            world.now += INTERVAL
            asyncio.run(runner.keep_alive(account_id))
        return events(caplog)

    assert renew(48) == ["keep_alive_ok"]
    assert renew(48) == ["keep_alive_ok"]
    world.scripted.refreshes = [raises(down())]
    assert renew(5) == ["keep_alive_failed"]
    world.scripted.refreshes = [returns({"token": "again"})]
    assert renew(5) == ["keep_alive_recovered"]
    world.scripted.refreshes = [raises(SessionExpired())]
    assert renew(3) == ["keep_alive_expired"]
    assert world.repo.list_runs(account_id, 10) == []


def test_a_refused_renewal_leads_to_sign_in_where_no_person_is_needed(world: World) -> None:
    account_id = kept(world, interactive=False)
    world.scripted.refreshes = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["refresh", "login", "fetch"]
    assert world.session(account_id) == {"token": "from-login"}


# A renewed session that could not be saved


class FullDisk:
    """Lets no session be written while ``full``, or for the next ``failures`` writes."""

    def __init__(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.full = False
        self.failures = 0
        self.refused = 0
        store = world.vault.store

        def guarded(account_id: str, kind: Any, value: dict[str, Any], **at: datetime) -> None:
            if kind == "session" and (self.full or self.failures):
                self.failures = max(self.failures - 1, 0)
                self.refused += 1
                raise OperationalError("insert", {}, Exception("disk full"))
            store(account_id, kind, value, **at)

        monkeypatch.setattr(world.vault, "store", guarded)


def numbered(sent: list[str]) -> Step[Session]:
    """A provider that notes what it was sent and hands out a new token each time."""

    async def refresh(ctx: Context, session: Session) -> Session:
        sent.append(session["token"])
        return {"token": f"pair-{len(sent)}"}

    return refresh


def test_one_failed_save_is_tried_again(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = kept(world)
    disk = FullDisk(world, monkeypatch)
    disk.failures = 1
    assert asyncio.run(world.runner().keep_alive(account_id)) is Refresh.DONE
    assert disk.refused == 1
    assert world.session(account_id) == {"token": "from-refresh"}


def test_a_session_that_cannot_be_saved_is_held_and_used(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    account_id = kept(world)
    disk = FullDisk(world, monkeypatch)
    disk.full = True
    sent: list[str] = []
    world.scripted.refreshes = [numbered(sent)]
    fetched: list[str] = []

    async def fetch(ctx: Context, session: Session) -> Snapshot:
        fetched.append(session["token"])
        return HOME

    world.scripted.fetches = [fetch]
    runner = world.runner()
    for _ in range(3):
        assert asyncio.run(runner.keep_alive(account_id)) is Refresh.UNSAVED
    # Each time the newest one is sent, never the spent one.
    assert sent == ["stored", "pair-1", "pair-2"]
    # The held session is young, so a check uses it as it is.
    assert asyncio.run(runner.check(account_id)) is RunOutcome.OK
    assert fetched == ["pair-3"] and len(sent) == 3
    assert world.session(account_id) == STORED
    disk.full = False
    runner.save_unsaved()
    assert world.session(account_id) == {"token": "pair-3"}
    assert "pair-" not in caplog.text + repr(runner.__dict__)


def test_a_session_saved_with_the_next_request_is_the_held_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = kept(world)
    disk = FullDisk(world, monkeypatch)
    disk.full = True
    sent: list[str] = []
    world.scripted.refreshes = [numbered(sent)]
    runner = world.runner()
    asyncio.run(runner.keep_alive(account_id))
    disk.full = False
    assert asyncio.run(runner.keep_alive(account_id)) is Refresh.DONE
    assert sent == ["stored", "pair-1"]
    assert world.session(account_id) == {"token": "pair-2"}


@pytest.mark.parametrize("meanwhile", ["sign_in", "deletion", "deletion_unannounced"])
def test_a_held_session_is_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    account_id = kept(world)
    disk = FullDisk(world, monkeypatch)
    disk.full = True
    runner = world.runner()
    asyncio.run(runner.keep_alive(account_id))
    disk.full = False
    if meanwhile == "sign_in":
        world.vault.store(account_id, "session", {"token": "signed-in"})
    else:
        world.repo.delete_account(account_id)
    if meanwhile != "deletion_unannounced":
        runner.drop_unsaved(account_id)
    runner.save_unsaved()
    if meanwhile == "sign_in":
        assert world.session(account_id) == {"token": "signed-in"}
    else:
        assert world.session(account_id) is None


# Keeping track of renewals must not decide how they go


def broken_notes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object) -> None:
        raise OperationalError("insert", {}, Exception("locked"))

    monkeypatch.setattr(world.repo, "save_renewal", fail)
    monkeypatch.setattr(world.repo, "load_renewal", fail)


def test_a_renewal_works_without_its_notes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = kept(world)
    broken_notes(world, monkeypatch)
    assert asyncio.run(world.runner().keep_alive(account_id)) is Refresh.DONE
    assert world.session(account_id) == {"token": "from-refresh"}


def test_a_check_renews_without_its_notes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = kept(world)
    broken_notes(world, monkeypatch)
    assert world.check(account_id) is RunOutcome.OK
    assert world.scripted.calls == ["refresh", "fetch"]


def test_a_refusal_is_acted_on_without_its_notes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = kept(world)
    broken_notes(world, monkeypatch)
    world.scripted.refreshes = [raises(SessionExpired())]
    runner = world.runner()
    assert asyncio.run(runner.keep_alive(account_id)) is Refresh.REFUSED
    assert world.state(account_id) is AccountState.ACTION_REQUIRED
    assert asyncio.run(runner.keep_alive(account_id)) is Refresh.SKIPPED
    assert world.scripted.calls == ["refresh"]
    # Kept in memory, so the running process still knows.
    assert runner.refused(account_id)


@pytest.mark.parametrize(
    "stored",
    [
        b"junk",
        b"[]",
        b"2026-12-23T08:00:00",
        b'{"at": "2026-12-23T08:00:00"}',
        b'{"at": "2026-12-23T08:00:00+00:00", "result": "nonsense"}',
        b"\xff",
    ],
)
def test_an_unreadable_note_counts_as_none(world: World, stored: bytes) -> None:
    account_id = kept(world)
    world.repo.save_renewal(account_id, stored)
    runner = world.runner()
    assert runner.last_attempt(account_id) is None
    assert asyncio.run(runner.keep_alive(account_id)) is Refresh.DONE
    assert runner.last_attempt(account_id) == NOW


def test_a_renewal_that_outlived_a_cancellation_is_logged_as_it_went(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    account_id = kept(world)

    async def run() -> None:
        started, answer = asyncio.Event(), asyncio.Event()

        async def slow(ctx: Context, session: Session) -> Session:
            started.set()
            await answer.wait()
            return {"token": "rotated"}

        world.scripted.refreshes = [slow]
        task = asyncio.create_task(world.runner().keep_alive(account_id))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert events(caplog) == ["keep_alive_ok"]


def test_a_restart_writes_no_second_line_and_knows_of_a_failure(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    account_id = kept(world)

    def renew() -> list[str]:
        caplog.clear()
        world.now += INTERVAL
        asyncio.run(world.runner(now=lambda: world.now).keep_alive(account_id))
        return events(caplog)

    assert renew() == ["keep_alive_ok"]
    assert renew() == []
    world.scripted.refreshes = [raises(down())]
    assert renew() == ["keep_alive_failed"]
    assert renew() == []
    world.scripted.refreshes = [returns({"token": "again"})]
    assert renew() == ["keep_alive_recovered"]


def test_a_check_signs_in_at_most_once_after_a_refused_renewal(world: World) -> None:
    account_id = kept(world, interactive=False)
    world.scripted.refreshes = [raises(SessionExpired())]
    world.scripted.fetches = [raises(SessionExpired())]
    assert world.check(account_id) is RunOutcome.FAILED
    assert world.scripted.calls == ["refresh", "login", "fetch"]
    assert world.state(account_id) is AccountState.ACTION_REQUIRED


def test_a_session_saved_late_keeps_the_time_it_was_obtained(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = kept(world)
    world.vault = Vault(world.repo, bytes(range(32)), lambda: world.now)
    disk = FullDisk(world, monkeypatch)
    disk.full = True
    runner = world.runner(now=lambda: world.now)
    asyncio.run(runner.keep_alive(account_id))
    disk.full = False
    world.now += timedelta(minutes=20)
    runner.save_unsaved()
    assert world.repo.secret_updated_at(account_id, "session") == NOW


@pytest.mark.parametrize("operation", ["check", "keep_alive"])
def test_a_session_that_cannot_be_saved_is_our_own_fault(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    caplog.set_level(logging.INFO)
    account_id = kept(world)
    FullDisk(world, monkeypatch).full = True
    result = asyncio.run(getattr(world.runner(), operation)(account_id))
    assert world.state(account_id) is not AccountState.ACTION_REQUIRED
    if operation == "check":
        assert result is RunOutcome.FAILED
        assert_failed(world, account_id, None, AccountState.FAILING)
        assert events(caplog) == ["keep_alive_unsaved", "check_save_error"]
    else:
        assert result is Refresh.UNSAVED
        assert events(caplog) == ["keep_alive_unsaved"]


def test_a_new_login_that_cannot_be_saved_is_our_own_fault_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = kept(world, interactive=False)
    world.scripted.refreshes = [raises(SessionExpired())]
    FullDisk(world, monkeypatch).full = True
    assert world.check(account_id) is RunOutcome.FAILED
    # The password is not sent again by itself.
    assert_failed(world, account_id, None, AccountState.ACTION_REQUIRED)


def count_note_reads(world: World, monkeypatch: pytest.MonkeyPatch, *, fail: bool) -> list[str]:
    reads: list[str] = []
    load = world.repo.load_renewal

    def counted(account_id: str) -> bytes | None:
        reads.append(account_id)
        if fail:
            raise OperationalError("select", {}, Exception("locked"))
        return load(account_id)

    monkeypatch.setattr(world.repo, "load_renewal", counted)
    return reads


@pytest.mark.parametrize("fail", [False, True], ids=["unreadable", "not_read"])
def test_only_a_read_that_failed_is_tried_again(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fail: bool,
) -> None:
    account_id = kept(world)
    world.repo.save_renewal(account_id, b"junk")
    reads = count_note_reads(world, monkeypatch, fail=fail)
    runner = world.runner()
    for _ in range(3):
        assert runner.last_attempt(account_id) is None
    assert len(reads) == (3 if fail else 1)
    assert caplog.text.count("the note about a renewal") == len(reads)


def test_a_cancelled_renewal_does_not_try_to_save_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = kept(world)
    disk = FullDisk(world, monkeypatch)
    disk.full = True

    async def run() -> None:
        started, answer = asyncio.Event(), asyncio.Event()

        async def slow(ctx: Context, session: Session) -> Session:
            started.set()
            await answer.wait()
            return {"token": "rotated"}

        world.scripted.refreshes = [slow]
        task = asyncio.create_task(world.runner().keep_alive(account_id))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0.01)
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert disk.refused == 1


# Services that are connected twice, and why a check stopped

PHONE, TV = "700111111", "700222222"


def service(number: str, *others: str, told: bool = True) -> Snapshot:
    """A sign-in that reads one billing account and names the others of the login."""
    amount = Money(1000, "RON")
    facts = BillFacts(f"bill-{number}", None, None, None, amount, amount)
    location = LocationFacts(number, f"…{number[-4:]}", (facts,))
    named = others if told else None
    return Snapshot((location,), complete=True, service=number, other_accounts=named)


def without_bills(number: str, *others: str) -> Snapshot:
    return Snapshot((), complete=False, service=number, other_accounts=others)


def one_per_service(world: World, **changes: Any) -> None:
    world.scripted.manifest = replace(world.scripted.manifest, unique_locations=True, **changes)


def reads(world: World, account_id: str, snapshot: Snapshot) -> RunOutcome:
    world.scripted.fetches = [returns(snapshot)]
    world.repo.set_state(account_id, AccountState.NEW)
    return world.check(account_id)


def numbers(world: World, account_id: str) -> list[str]:
    return [item.provider_location_id for item in world.repo.list_locations(account_id)]


def stopped(world: World, account_id: str) -> tuple[str, str, str | None] | None:
    note = world.repo.read_records().stopped.get(account_id)
    return None if note is None else (note.category, note.detail, note.holder)


def told(world: World, account_id: str) -> tuple[str, ...] | None:
    return world.repo.read_records().other_accounts.get(account_id)


def test_a_service_connected_twice_is_not_stored_again(world: World) -> None:
    one_per_service(world)
    first, second = world.account(session=STORED), world.account(session=STORED)
    assert reads(world, first, service(PHONE, TV)) is RunOutcome.OK
    assert reads(world, second, service(PHONE, TV)) is RunOutcome.FAILED
    assert world.state(second) is AccountState.ACTION_REQUIRED
    assert world.repo.list_runs(second, 1)[0].category == ErrorCategory.ACTION_REQUIRED
    assert numbers(world, second) == [] and world.repo.list_bills(second) == []
    assert told(world, second) is None
    assert stopped(world, second) == ("action_required", "service_taken", first)
    assert numbers(world, first) == [PHONE] and world.state(first) is AccountState.OK
    # Deleting the other account frees the service.
    world.repo.delete_account(first)
    assert reads(world, second, service(PHONE, TV)) is RunOutcome.OK
    assert numbers(world, second) == [PHONE] and stopped(world, second) is None


@pytest.mark.parametrize("connected_elsewhere", [False, True])
def test_an_account_keeps_the_service_of_its_first_check(
    world: World, connected_elsewhere: bool
) -> None:
    one_per_service(world)
    phone = world.account(session=STORED)
    assert reads(world, phone, service(PHONE, TV)) is RunOutcome.OK
    holder = None
    if connected_elsewhere:
        holder = world.account(session=STORED)
        assert reads(world, holder, service(TV, PHONE)) is RunOutcome.OK
    before = (world.repo.list_locations(phone), world.repo.list_bills(phone), told(world, phone))
    assert reads(world, phone, service(TV)) is RunOutcome.FAILED
    assert world.state(phone) is AccountState.ACTION_REQUIRED
    after = (world.repo.list_locations(phone), world.repo.list_bills(phone), told(world, phone))
    assert after == before
    assert stopped(world, phone) == ("action_required", "service_changed", holder)
    assert reads(world, phone, service(PHONE, TV)) is RunOutcome.OK
    assert stopped(world, phone) is None


def test_two_accounts_checked_at_once_do_not_both_store_a_service(world: World) -> None:
    one_per_service(world)
    first, second = world.account(session=STORED), world.account(session=STORED)
    both = asyncio.Event()
    waiting: list[Context] = []

    async def together(ctx: Context, session: Session) -> Snapshot:
        waiting.append(ctx)
        if len(waiting) == 2:
            both.set()
        await both.wait()
        return service(PHONE)

    world.scripted.fetches = [together]
    runner = world.runner()

    async def check_both() -> list[RunOutcome]:
        return list(await asyncio.gather(runner.check(first), runner.check(second)))

    assert sorted(asyncio.run(check_both())) == [RunOutcome.FAILED, RunOutcome.OK]
    assert numbers(world, first) + numbers(world, second) == [PHONE]


def test_only_connectors_with_unique_locations_are_compared(world: World) -> None:
    first, second = world.account(session=STORED), world.account(session=STORED)
    for account_id in (first, second):
        assert reads(world, account_id, service(PHONE, TV)) is RunOutcome.OK
    assert reads(world, first, service(TV)) is RunOutcome.OK
    assert numbers(world, second) == [PHONE] and told(world, second) is None


def test_the_other_services_that_were_last_told_are_kept(world: World) -> None:
    one_per_service(world)
    account = world.account(session=STORED)
    reads(world, account, service(PHONE, TV))
    assert told(world, account) == (TV,)
    reads(world, account, service(PHONE, told=False))
    assert told(world, account) == (TV,)
    reads(world, account, service(PHONE))
    assert told(world, account) == ()


def test_why_a_check_failed_is_kept_until_one_succeeds(world: World) -> None:
    account = world.account(session=STORED)
    world.scripted.fetches = [raises(down())]
    world.check(account)
    assert stopped(world, account) == ("provider_unavailable", "network_error", None)
    # An interrupted check says nothing new.
    run = world.repo.start_run(account, NOW)
    world.repo.finish_run(run, RunOutcome.INTERRUPTED, None, 0, NOW)
    assert stopped(world, account) is not None
    for snapshot in (HOME, replace(HOME, complete=False)):
        world.scripted.fetches = [raises(down())]
        world.check(account)
        world.scripted.fetches = [returns(snapshot)]
        world.check(account)
        assert stopped(world, account) is None


@pytest.mark.parametrize(
    ("kept", "detail"), [(timedelta(minutes=30), "renewal_refused"), (None, "sign_in_needed")]
)
def test_a_renewal_refused_during_a_check_is_named(
    world: World, kept: timedelta | None, detail: str
) -> None:
    world.scripted = Scripted(interactive=True)
    world.scripted.manifest = replace(world.scripted.manifest, keep_alive=kept)
    account = world.account(session=STORED)
    world.scripted.fetches = [raises(SessionExpired())]
    world.scripted.refreshes = [raises(SessionExpired())]
    world.check(account)
    assert stopped(world, account) == ("action_required", detail, None)


def test_a_refused_keep_alive_is_named(world: World) -> None:
    world.scripted = Scripted(interactive=True)
    account = world.account(session=STORED)
    world.scripted.refreshes = [raises(SessionExpired())]
    world.keep_alive(account)
    assert world.state(account) is AccountState.ACTION_REQUIRED
    assert stopped(world, account) == ("action_required", "renewal_refused", None)


@pytest.mark.parametrize(
    "junk", [b"", b"\xff", b"{", b"5", b'{"category": 1, "detail": []}', b"[1, 2]", b"[" * 100_000]
)
def test_a_damaged_note_is_as_if_there_were_none(world: World, junk: bytes) -> None:
    one_per_service(world)
    account = world.account(session=STORED)
    for name in ("stopped", "others"):
        world.repo.set_meta(f"{name}:{account}", junk)
    assert stopped(world, account) is None and told(world, account) is None
    assert reads(world, account, service(PHONE, TV)) is RunOutcome.OK
    assert told(world, account) == (TV,)


def bound(world: World, account_id: str) -> frozenset[str] | None:
    return world.repo.read_records().bindings.get(account_id)


def test_a_service_without_bills_binds_the_account_too(world: World) -> None:
    one_per_service(world)
    phone, television = world.account(session=STORED), world.account(session=STORED)
    assert reads(world, phone, service(PHONE, TV)) is RunOutcome.OK
    assert reads(world, phone, without_bills(TV, PHONE)) is RunOutcome.FAILED
    assert stopped(world, phone) == ("action_required", "service_changed", None)
    assert world.state(phone) is AccountState.ACTION_REQUIRED
    assert bound(world, phone) == frozenset({PHONE}) and told(world, phone) == (TV,)
    assert reads(world, television, without_bills(TV, PHONE)) is RunOutcome.PARTIAL
    assert bound(world, television) == frozenset({TV}) and told(world, television) == (PHONE,)
    second = world.account(session=STORED)
    assert reads(world, second, without_bills(TV)) is RunOutcome.FAILED
    assert stopped(world, second) == ("action_required", "service_taken", television)
    assert bound(world, second) is None and told(world, second) is None
    world.repo.delete_account(television)
    assert world.repo.get_meta(f"service:{television}") is None
    assert reads(world, second, without_bills(TV)) is RunOutcome.PARTIAL


def test_two_first_checks_of_a_service_without_bills_do_not_both_bind(world: World) -> None:
    one_per_service(world)
    first, second = world.account(session=STORED), world.account(session=STORED)
    world.scripted.fetches = [returns(without_bills(PHONE))]
    runner = world.runner()

    async def check_both() -> list[RunOutcome]:
        return list(await asyncio.gather(runner.check(first), runner.check(second)))

    assert sorted(asyncio.run(check_both())) == [RunOutcome.FAILED, RunOutcome.PARTIAL]
    assert [bound(world, first), bound(world, second)].count(None) == 1


def test_a_stored_location_binds_an_account_without_a_note(world: World) -> None:
    one_per_service(world)
    phone = world.account(session=STORED)
    world.repo.save_locations(phone, service(PHONE).locations, NOW)
    assert bound(world, phone) == frozenset({PHONE})
    assert reads(world, phone, without_bills(TV)) is RunOutcome.FAILED
    other = world.account(session=STORED)
    assert reads(world, other, without_bills(PHONE)) is RunOutcome.FAILED
    assert stopped(world, other) == ("action_required", "service_taken", phone)


@pytest.mark.parametrize(
    "snapshot",
    [
        replace(service(PHONE), service=None),
        replace(service(PHONE), service=TV),
        without_bills("not-a-number"),
        without_bills("7" * 33),
    ],
)
def test_a_report_that_does_not_name_its_service_stores_nothing(
    world: World, snapshot: Snapshot
) -> None:
    one_per_service(world)
    account = world.account(session=STORED)
    assert reads(world, account, snapshot) is RunOutcome.FAILED
    assert world.repo.list_locations(account) == [] and bound(world, account) is None


@pytest.mark.parametrize("junk", [b'"\\ud800"', b'""', b'"abc"', b"5", b"[1]", b"{", b'"\\u0661"'])
def test_a_damaged_binding_is_as_if_there_were_none(world: World, junk: bytes) -> None:
    one_per_service(world)
    account = world.account(session=STORED)
    world.repo.set_meta(f"service:{account}", junk)
    assert bound(world, account) is None
    assert reads(world, account, service(PHONE)) is RunOutcome.OK
    assert bound(world, account) == frozenset({PHONE})
