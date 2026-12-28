import logging
import mmap
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, func, insert, select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.storage import repo as repo_module
from bill_collector.storage.repo import (
    Account,
    AccountState,
    Bill,
    DuplicateIdError,
    HouseholdInUseError,
    NotFoundError,
    Repo,
    RunOutcome,
    Stopped,
    WebSession,
    open_database,
)
from bill_collector.storage.tables import login_attempt, metadata

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
NAIVE = NOW.replace(tzinfo=None)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = open_database(tmp_path / "data")
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine: Engine) -> Repo:
    return Repo(engine)


@pytest.fixture
def account(repo: Repo) -> Account:
    home = repo.add_household("Home")
    return repo.add_account(home.id, "simulated", "Main")


def ron(minor: int) -> Money:
    return Money(minor, "RON")


def bill(bill_id: str = "b1", remaining: Money | None = None) -> BillFacts:
    return BillFacts(
        provider_bill_id=bill_id,
        number="N-1",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 28),
        total=ron(10_000),
        remaining=remaining,
    )


def at(*bills: BillFacts, location: str = "loc1", balance: Money | None = None) -> LocationFacts:
    return LocationFacts(location, f"label of {location}", bills, balance)


def count(engine: Engine, table: str) -> int:
    with engine.connect() as connection:
        query = select(func.count()).select_from(metadata.tables[table])
        return int(connection.execute(query).scalar_one())


# Bills and locations


def test_saving_twice_updates_instead_of_duplicating(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill(remaining=ron(10_000)))], NOW)
    repo.save_locations(account.id, [at(bill(remaining=ron(2_500)))], LATER)

    [stored] = repo.list_bills()
    assert stored.remaining == ron(2_500)
    assert (stored.first_seen, stored.last_seen) == (NOW, LATER)
    assert len(repo.list_locations()) == 1


@pytest.mark.parametrize(
    "facts",
    [
        BillFacts("full", "N", date(2026, 1, 2), date(2026, 2, 3), ron(5), Money(-3, "EUR")),
        BillFacts("empty", None, None, None, None, None),
        BillFacts("claims", None, None, None, ron(0), ron(0), True, "Achitată"),
    ],
    ids=lambda facts: facts.provider_bill_id,
)
def test_bill_facts_read_back_equal(repo: Repo, account: Account, facts: BillFacts) -> None:
    repo.save_locations(account.id, [at(facts)], NOW)

    [stored] = repo.list_bills()
    assert stored.facts == facts
    assert stored.manual_paid_at is None


def test_missing_bill_keeps_last_state(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill("b1", ron(700)), bill("b2", ron(900)))], NOW)
    repo.save_locations(account.id, [at(bill("b2", ron(900)))], LATER)

    stored = {b.provider_bill_id: b for b in repo.list_bills()}
    assert stored["b1"].remaining == ron(700)
    assert stored["b1"].last_seen == NOW
    assert stored["b2"].last_seen == LATER


def test_missing_location_is_left_untouched(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill(), location="a", balance=ron(5))], NOW)
    repo.save_locations(account.id, [at(location="b")], LATER)

    stored = {x.provider_location_id: x for x in repo.list_locations()}
    assert (stored["a"].balance, stored["a"].balance_at) == (ron(5), NOW)
    assert len(repo.list_bills()) == 1


def test_provided_balance_replaces_the_stored_one(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(balance=ron(1_234))], NOW)
    [first] = repo.list_locations()
    repo.save_locations(account.id, [at(balance=ron(0))], LATER)
    [second] = repo.list_locations()

    assert (first.balance, first.balance_at, first.balance_given_at) == (ron(1_234), NOW, NOW)
    assert (second.balance, second.balance_at) == (ron(0), LATER)
    assert second.balance_given_at == LATER and second.balance_from is None
    assert second.id == first.id


def test_a_balance_that_is_left_out_is_kept_with_its_time(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at()], NOW - timedelta(days=1))
    [never] = repo.list_locations()
    assert (never.balance, never.balance_given_at, never.balance_from) == (None, None, None)
    repo.save_locations(account.id, [at(balance=ron(1_234))], NOW)
    repo.save_locations(account.id, [at(balance=None)], LATER)

    [kept] = repo.list_locations()
    assert (kept.balance, kept.balance_at, kept.balance_from) == (ron(1_234), LATER, NOW)


def test_what_a_report_leaves_out_of_a_bill_is_kept(repo: Repo, account: Account) -> None:
    full = bill(remaining=ron(500))
    repo.save_locations(account.id, [at(full)], NOW)
    [first] = repo.list_bills()
    assert (first.remaining_given_at, first.remaining_from) == (NOW, None)
    repo.save_locations(
        account.id, [at(BillFacts("b1", None, None, None, None, None, provider_status="?"))], LATER
    )

    [kept] = repo.list_bills()
    assert kept.facts == replace(full, provider_status="?")
    assert (kept.last_seen, kept.remaining_from) == (LATER, NOW)


@pytest.mark.parametrize(
    ("before", "total", "after"),
    [
        (ron(0), ron(10_000), ron(0)),
        (ron(0), None, ron(0)),
        (ron(0), ron(12_000), None),
        (ron(0), Money(10_000, "EUR"), None),
        (ron(-5), ron(12_000), None),
        (ron(500), ron(10_000), ron(500)),
        (ron(500), None, ron(500)),
        (ron(500), ron(12_000), None),
        (ron(500), ron(8_000), None),
    ],
)
def test_a_bill_with_another_total_and_no_amount_is_unknown_again(
    repo: Repo, account: Account, before: Money, total: Money | None, after: Money | None
) -> None:
    repo.save_locations(account.id, [at(bill(remaining=before))], NOW)
    repo.save_locations(account.id, [at(replace(bill(), total=total))], LATER)

    [stored] = repo.list_bills()
    assert stored.remaining == after
    assert stored.remaining_given_at == (None if after is None else NOW)


@pytest.mark.parametrize("says_paid", [False, True])
@pytest.mark.parametrize(
    ("first", "total", "holds"),
    [
        (ron(10_000), ron(10_000), True),
        (ron(10_000), None, True),
        (ron(10_000), ron(15_000), False),
        (ron(10_000), Money(10_000, "EUR"), False),
        # Without an earlier total, the remaining amount is what the mark was made against.
        (None, ron(500), True),
        (None, ron(15_000), False),
    ],
)
def test_a_mark_ends_with_another_total_and_no_amount(
    repo: Repo,
    account: Account,
    first: Money | None,
    total: Money | None,
    holds: bool,
    says_paid: bool,
) -> None:
    repo.save_locations(account.id, [at(replace(bill(remaining=ron(500)), total=first))], NOW)
    repo.set_manual_paid(repo.list_bills()[0].id, True, NOW)
    changed = replace(bill(), total=total, explicitly_paid=says_paid)
    repo.save_locations(account.id, [at(changed)], LATER)

    [stored] = repo.list_bills()
    assert (stored.manual_paid_at is not None) is holds
    assert stored.remaining == (ron(500) if holds and not says_paid else None)


@pytest.mark.parametrize(
    ("first", "total", "holds"),
    [
        (ron(10_000), ron(10_000), True),
        (ron(10_000), None, True),
        (ron(10_000), ron(15_000), False),
        (ron(10_000), Money(10_000, "EUR"), False),
        # There was no total before, so naming one is no change.
        (None, ron(15_000), True),
    ],
)
def test_a_mark_ends_with_another_total_even_if_the_old_amount_is_repeated(
    repo: Repo, account: Account, first: Money | None, total: Money | None, holds: bool
) -> None:
    repo.save_locations(account.id, [at(replace(bill(remaining=ron(500)), total=first))], NOW)
    repo.set_manual_paid(repo.list_bills()[0].id, True, NOW)
    repo.save_locations(account.id, [at(replace(bill(remaining=ron(500)), total=total))], LATER)

    [stored] = repo.list_bills()
    assert (stored.manual_paid_at is not None) is holds
    assert stored.remaining == ron(500) and stored.total_changed_at is None


def test_a_first_total_for_a_bill_without_amounts_is_no_change(
    repo: Repo, account: Account
) -> None:
    repo.save_locations(account.id, [at(replace(bill(), total=None))], NOW)
    repo.set_manual_paid(repo.list_bills()[0].id, True, NOW)
    repo.save_locations(account.id, [at(bill())], LATER)

    [stored] = repo.list_bills()
    assert (stored.manual_paid_at, stored.total_changed_at) == (NOW, None)


def test_when_a_total_changed_is_kept_until_the_provider_gives_an_amount(
    repo: Repo, account: Account
) -> None:
    def changed_at() -> datetime | None:
        return repo.list_bills()[0].total_changed_at

    repo.save_locations(account.id, [at(bill())], NOW)
    assert changed_at() is None
    repo.save_locations(account.id, [at(replace(bill(), total=ron(12_000)))], LATER)
    assert changed_at() == LATER
    for total in (ron(12_000), None):
        repo.save_locations(account.id, [at(replace(bill(), total=total))], LATER + timedelta(1))
        assert changed_at() == LATER
    # "Paid" may be taken back, so it does not end this.
    for says_paid in (True, False):
        facts = replace(bill(), total=None, explicitly_paid=says_paid)
        repo.save_locations(account.id, [at(facts)], LATER + timedelta(2))
        assert changed_at() == LATER
    repo.save_locations(account.id, [at(bill(remaining=ron(12_000)))], LATER + timedelta(3))
    assert changed_at() is None


def test_a_total_that_changes_as_the_bill_is_called_paid_is_remembered(
    repo: Repo, account: Account
) -> None:
    repo.save_locations(account.id, [at(bill())], NOW)
    repo.save_locations(
        account.id, [at(replace(bill(), total=ron(12_000), explicitly_paid=True))], LATER
    )

    assert repo.list_bills()[0].total_changed_at == LATER


def test_a_bill_called_paid_has_no_amount_left(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill(remaining=ron(500)))], NOW)
    repo.save_locations(account.id, [at(replace(bill(), explicitly_paid=True))], LATER)
    [paid] = repo.list_bills()
    assert (paid.remaining, paid.remaining_given_at, paid.explicitly_paid) == (None, None, True)
    # Neither is known once the provider no longer says so.
    repo.save_locations(account.id, [at(bill())], LATER)
    [stored] = repo.list_bills()
    assert (stored.remaining, stored.explicitly_paid) == (None, False)


def test_same_bill_id_in_two_locations_is_two_bills(repo: Repo, account: Account) -> None:
    items = [at(bill(remaining=ron(1)), location="a"), at(bill(remaining=ron(2)), location="b")]
    repo.save_locations(account.id, items, NOW)

    stored = repo.list_bills()
    assert len({b.location_id for b in stored}) == 2
    assert sorted(b.remaining.minor for b in stored if b.remaining) == [1, 2]


def test_two_accounts_keep_their_own_locations(repo: Repo, account: Account) -> None:
    other = repo.add_account(account.household_id, "simulated", "Second")
    repo.save_locations(account.id, [at(bill())], NOW)
    repo.save_locations(other.id, [at(bill())], NOW)

    assert len(repo.list_bills()) == 2
    assert [x.account_id for x in repo.list_locations(other.id)] == [other.id]
    assert len(repo.list_bills(other.id)) == 1


@pytest.mark.parametrize(
    "items",
    [
        [at(bill("b1", ron(1)), bill("b1", ron(0)))],
        [at(bill("b1")), at(bill("b2"))],
    ],
    ids=["bill", "location"],
)
def test_duplicate_ids_are_refused_and_nothing_is_saved(
    repo: Repo, account: Account, items: list[LocationFacts]
) -> None:
    with pytest.raises(DuplicateIdError, match="twice") as error:
        repo.save_locations(account.id, items, NOW)

    assert isinstance(error.value, ValueError)
    assert not any(value in str(error.value) for value in ("b1", "b2", "loc1"))
    assert repo.list_locations() == [] and repo.list_bills() == []


def test_save_is_one_transaction(repo: Repo, account: Account) -> None:
    too_big = bill("b2", Money(2**70, "RON"))
    with pytest.raises(OverflowError):
        repo.save_locations(account.id, [at(bill()), at(too_big, location="b")], NOW)

    assert repo.list_locations() == [] and repo.list_bills() == []


def test_save_for_unknown_account_is_refused(repo: Repo) -> None:
    with pytest.raises(NotFoundError):
        repo.save_locations("nope", [at(bill())], NOW)


@pytest.mark.parametrize(
    ("before", "after", "kept"),
    [
        (ron(500), ron(500), True),
        (None, None, True),
        (ron(500), ron(400), False),
        (ron(500), ron(0), False),
        (ron(500), Money(500, "EUR"), False),
        (None, ron(500), False),
        # Nothing was said, so nothing has changed.
        (ron(500), None, True),
    ],
)
def test_manual_paid_survives_same_amount_but_not_changed_amount(
    repo: Repo, account: Account, before: Money | None, after: Money | None, kept: bool
) -> None:
    repo.save_locations(account.id, [at(bill(remaining=before))], NOW)
    [stored] = repo.list_bills()
    repo.set_manual_paid(stored.id, True, NOW)
    repo.save_locations(account.id, [at(bill(remaining=after))], LATER)

    [stored] = repo.list_bills()
    assert stored.manual_paid_at == (NOW if kept else None)


def test_manual_paid_can_be_reverted(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill())], NOW)
    [stored] = repo.list_bills()
    repo.set_manual_paid(stored.id, True, NOW)
    repo.set_manual_paid(stored.id, False, LATER)

    assert repo.list_bills()[0].manual_paid_at is None


# Households


def test_reassigned_location_keeps_household_after_save(repo: Repo, account: Account) -> None:
    parents = repo.add_household("Parents")
    repo.save_locations(account.id, [at()], NOW)
    [location] = repo.list_locations()
    assert (location.household_id, location.effective_household_id) == (None, account.household_id)

    repo.assign_location(location.id, parents.id)
    repo.save_locations(account.id, [at()], LATER)
    [location] = repo.list_locations()
    assert (location.household_id, location.effective_household_id) == (parents.id, parents.id)

    repo.assign_location(location.id, None)
    [location] = repo.list_locations()
    assert (location.household_id, location.effective_household_id) == (None, account.household_id)


def test_slugs(repo: Repo) -> None:
    names = ["Părinți", "Părinți", "!!!", "!!!", "  Casa de la Țară, nr. 2 ", "parinti-2"]

    households = [repo.add_household(name) for name in names]

    assert [h.slug for h in households] == [
        "parinti",
        "parinti-2",
        "household",
        "household-2",
        "casa-de-la-tara-nr-2",
        "parinti-2-2",
    ]
    assert households[0].name == "Părinți"
    assert sorted(repo.list_households(), key=lambda h: h.slug) == sorted(
        households, key=lambda h: h.slug
    )


def test_slug_is_unique_in_the_database(engine: Engine, repo: Repo) -> None:
    repo.add_household("Home")
    row = {"id": "x", "name": "Other", "slug": "home"}
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(insert(metadata.tables["household"]).values(row))


def test_ids_are_random_and_url_safe(repo: Repo, account: Account) -> None:
    other = repo.add_account(account.household_id, "simulated", "Main")

    assert account.id != other.id and account.short_id != other.short_id
    assert len(account.id) == 22 and len(account.short_id) == 8
    assert all(c.isalnum() or c in "-_" for c in account.id + account.short_id)


def test_account_reads_back(repo: Repo, account: Account) -> None:
    assert account.state is AccountState.NEW
    assert repo.list_accounts() == [account]

    repo.set_state(account.id, AccountState.ACTION_REQUIRED)
    assert repo.list_accounts()[0].state is AccountState.ACTION_REQUIRED


def test_household_in_use_cannot_be_deleted(repo: Repo, account: Account) -> None:
    parents = repo.add_household("Parents")
    repo.save_locations(account.id, [at()], NOW)
    repo.assign_location(repo.list_locations()[0].id, parents.id)

    for used in (account.household_id, parents.id):
        with pytest.raises(HouseholdInUseError, match="in use") as error:
            repo.delete_household(used)
        assert isinstance(error.value, ValueError)
    assert len(repo.list_households()) == 2

    repo.assign_location(repo.list_locations()[0].id, None)
    repo.delete_household(parents.id)
    assert [h.id for h in repo.list_households()] == [account.household_id]


def test_unknown_ids_are_refused(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at()], NOW)
    location_id = repo.list_locations()[0].id
    actions: list[Callable[[], object]] = [
        lambda: repo.add_account("nope", "simulated", "x"),
        lambda: repo.assign_location("nope", None),
        lambda: repo.assign_location(location_id, "nope"),
        lambda: repo.set_manual_paid("nope", True, NOW),
        lambda: repo.set_state("nope", AccountState.OK),
        lambda: repo.start_run("nope", NOW),
        lambda: repo.finish_run("nope", RunOutcome.OK, None, 0, NOW),
        lambda: repo.put_secret("nope", "session", b"x", NOW),
    ]
    for action in actions:
        with pytest.raises(NotFoundError):
            action()


# Deleting


def test_delete_account_removes_everything(engine: Engine, repo: Repo, account: Account) -> None:
    keep = repo.add_account(account.household_id, "simulated", "Keep")
    for one in (account, keep):
        repo.save_locations(one.id, [at(bill())], NOW)
        repo.put_secret(one.id, "session", b"sealed", NOW)
        repo.start_run(one.id, NOW)

    repo.delete_account(account.id)

    assert [a.id for a in repo.list_accounts()] == [keep.id]
    for table in ("secret", "location", "bill", "check_run"):
        assert count(engine, table) == 1, table


# Runs


def test_attempts_go_with_their_account(engine: Engine, repo: Repo, account: Account) -> None:
    repo.add_login_attempt(account.id, NOW, older_than=NOW - timedelta(days=1))
    repo.delete_account(account.id)
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(login_attempt)) == 0


def test_an_attempt_for_an_unknown_account_is_refused(repo: Repo) -> None:
    with pytest.raises(NotFoundError):
        repo.add_login_attempt("no-such", NOW, older_than=NOW - timedelta(days=1))


def test_runs_are_listed_newest_first(repo: Repo, account: Account) -> None:
    other = repo.add_account(account.household_id, "simulated", "Second")
    ids = [repo.start_run(account.id, NOW + timedelta(hours=hour)) for hour in (1, 3, 2)]
    repo.start_run(other.id, LATER)

    assert [r.id for r in repo.list_runs(account.id, 10)] == [ids[1], ids[2], ids[0]]
    assert [r.id for r in repo.list_runs(account.id, 1)] == [ids[1]]


def test_run_lifecycle(repo: Repo, account: Account) -> None:
    run_id = repo.start_run(account.id, NOW)
    [run] = repo.list_runs(account.id, 1)
    assert (run.outcome, run.finished_at, run.category, run.bills) == (
        RunOutcome.RUNNING,
        None,
        None,
        0,
    )

    repo.finish_run(run_id, RunOutcome.PARTIAL, "rate_limited", 3, LATER)
    [run] = repo.list_runs(account.id, 1)
    assert (run.started_at, run.finished_at) == (NOW, LATER)
    assert (run.outcome, run.category, run.bills) == (RunOutcome.PARTIAL, "rate_limited", 3)


def test_finishing_a_run_can_set_the_state_of_its_account(repo: Repo, account: Account) -> None:
    other = repo.add_account(account.household_id, "c", "Other")
    run_id = repo.start_run(account.id, NOW)
    repo.finish_run(run_id, RunOutcome.OK, None, 0, NOW, state=AccountState.OK)
    states = {item.id: item.state for item in repo.list_accounts()}
    assert states == {account.id: AccountState.OK, other.id: AccountState.NEW}
    with pytest.raises(NotFoundError):
        repo.finish_run(run_id, RunOutcome.FAILED, None, 0, NOW, state=AccountState.FAILING)
    assert {item.id: item.state for item in repo.list_accounts()} == states


def test_interrupt_closes_only_open_runs(repo: Repo, account: Account) -> None:
    done = repo.start_run(account.id, NOW)
    repo.finish_run(done, RunOutcome.OK, None, 1, NOW)
    repo.start_run(account.id, NOW + timedelta(hours=1))

    assert repo.interrupt_open_runs(LATER) == 1
    assert repo.interrupt_open_runs(LATER) == 0
    assert [(r.outcome, r.finished_at) for r in repo.list_runs(account.id, 5)] == [
        (RunOutcome.INTERRUPTED, LATER),
        (RunOutcome.OK, NOW),
    ]
    with pytest.raises(NotFoundError):
        repo.finish_run(done, RunOutcome.FAILED, None, 0, LATER)


def test_a_run_cannot_finish_as_running(repo: Repo, account: Account) -> None:
    run_id = repo.start_run(account.id, NOW)
    with pytest.raises(ValueError, match="running"):
        repo.finish_run(run_id, RunOutcome.RUNNING, None, 0, NOW)


# Secrets and meta


def test_secrets_are_stored_per_account_and_kind(repo: Repo, account: Account) -> None:
    assert repo.get_secret(account.id, "session") is None
    assert repo.secret_updated_at(account.id, "session") is None

    repo.put_secret(account.id, "session", b"one", NOW)
    repo.put_secret(account.id, "credentials", b"cred", NOW)
    # Random IDs cannot contain a space or "!", so the check below cannot fail by chance.
    repo.put_secret(account.id, "session", b"sealed value!", LATER)

    assert repo.get_secret(account.id, "session") == b"sealed value!"
    assert repo.get_secret(account.id, "credentials") == b"cred"
    assert repo.secret_updated_at(account.id, "session") == LATER
    assert [(s.account_id, s.kind, s.sealed, s.updated_at) for s in repo.list_secrets()] == [
        (account.id, "credentials", b"cred", NOW),
        (account.id, "session", b"sealed value!", LATER),
    ]
    assert "sealed value!" not in repr(repo.list_secrets())


def test_replace_secrets_writes_secrets_and_meta_together(repo: Repo, account: Account) -> None:
    repo.put_secret(account.id, "session", b"old", NOW)
    repo.set_meta("marker", b"old-marker")
    resealed = [replace(s, sealed=b"new") for s in repo.list_secrets()]

    repo.replace_secrets(resealed, {"marker": b"new-marker"})

    assert repo.get_secret(account.id, "session") == b"new"
    assert repo.secret_updated_at(account.id, "session") == NOW
    assert repo.get_meta("marker") == b"new-marker"


def test_failed_replace_secrets_changes_nothing(repo: Repo, account: Account) -> None:
    repo.put_secret(account.id, "session", b"old", NOW)
    repo.set_meta("marker", b"old-marker")
    [good] = repo.list_secrets()
    items = [replace(good, sealed=b"new"), replace(good, account_id="gone")]

    with pytest.raises(NotFoundError):
        repo.replace_secrets(items, {"marker": b"new-marker"})

    assert repo.get_secret(account.id, "session") == b"old"
    assert repo.get_meta("marker") == b"old-marker"


def test_a_sign_in_attempt_is_recorded_with_the_state(repo: Repo, account: Account) -> None:
    repo.begin_sign_in(account.id, NOW, state=AccountState.ACTION_REQUIRED)
    [stored] = repo.list_accounts()
    assert (stored.state, stored.last_sign_in_at) == (AccountState.ACTION_REQUIRED, NOW)
    repo.begin_sign_in(account.id, LATER)
    [stored] = repo.list_accounts()
    assert (stored.state, stored.last_sign_in_at) == (AccountState.ACTION_REQUIRED, LATER)
    with pytest.raises(NotFoundError):
        repo.begin_sign_in("nope", NOW)
    with pytest.raises(ValueError, match="timezone"):
        repo.begin_sign_in(account.id, NAIVE)


def test_a_sign_in_is_saved_with_the_state_or_not_at_all(repo: Repo, account: Account) -> None:
    repo.put_secret(account.id, "session", b"old", NOW)
    repo.set_state(account.id, AccountState.ACTION_REQUIRED)

    repo.save_sign_in(account.id, {"credentials": b"c", "session": b"s"}, LATER)

    assert repo.get_secret(account.id, "credentials") == b"c"
    assert repo.get_secret(account.id, "session") == b"s"
    assert repo.secret_updated_at(account.id, "session") == LATER
    assert repo.list_accounts()[0].state is AccountState.NEW
    with pytest.raises(NotFoundError):
        repo.save_sign_in("gone", {"credentials": b"c"}, NOW)
    wrong: Any = {"session": b"x", "other": b"x"}
    with pytest.raises(IntegrityError):
        repo.save_sign_in(account.id, wrong, NOW)
    assert repo.get_secret(account.id, "session") == b"s"


def test_meta(repo: Repo) -> None:
    assert repo.get_meta("k") is None
    repo.set_meta("k", b"1")
    repo.set_meta("k", b"2")
    assert repo.get_meta("k") == b"2"


def test_first_marker_stays(repo: Repo) -> None:
    assert repo.ensure_marker(b"first") == b"first"
    assert repo.ensure_marker(b"second") == b"first"
    assert repo.get_meta("vault-marker") == b"first"


def test_no_marker_is_added_to_existing_secrets(repo: Repo, account: Account) -> None:
    repo.put_secret(account.id, "session", b"sealed", NOW)
    assert repo.ensure_marker(b"late") is None
    assert repo.get_meta("vault-marker") is None


def test_marker_and_database_id_have_one_winner(repo: Repo) -> None:
    with ThreadPoolExecutor(8) as pool:
        markers = set(pool.map(repo.ensure_marker, [bytes([n]) for n in range(8)]))
    assert markers == {repo.get_meta("vault-marker")}

    repo.reset_secrets()
    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(lambda _: repo.ensure_database_id(), range(8)))
    assert len(ids) == 1


def test_database_id_is_random_and_stays(repo: Repo, tmp_path: Path) -> None:
    first = repo.ensure_database_id()
    assert first is not None and len(bytes.fromhex(first)) == 16
    repo.ensure_marker(b"marker")
    assert repo.ensure_database_id() == first

    engine = open_database(tmp_path / "other")
    assert Repo(engine).ensure_database_id() != first
    engine.dispose()


@pytest.mark.parametrize("existing", ["marker", "secret"])
def test_no_database_id_is_added_to_a_used_vault(
    repo: Repo, account: Account, existing: str
) -> None:
    if existing == "marker":
        repo.ensure_marker(b"marker")
    else:
        repo.put_secret(account.id, "session", b"sealed", NOW)
    assert repo.ensure_database_id() is None
    assert repo.get_meta("database-id") is None


def test_reset_secrets_keeps_bills(repo: Repo, account: Account) -> None:
    first_id = repo.ensure_database_id()
    repo.ensure_marker(b"marker")
    repo.set_meta("other", b"kept")
    second = repo.add_account(account.household_id, "simulated", "Second")
    repo.set_state(second.id, AccountState.OK)
    repo.save_locations(account.id, [at(bill())], NOW)
    for owner in (account, second):
        repo.put_secret(owner.id, "credentials", b"sealed", NOW)
        repo.put_secret(owner.id, "session", b"sealed", NOW)

    repo.reset_secrets()

    assert repo.list_secrets() == []
    assert repo.get_meta("vault-marker") is None
    assert repo.get_meta("other") == b"kept"
    assert repo.get_meta("database-id") not in (None, str(first_id).encode())
    assert {a.state for a in repo.list_accounts()} == {AccountState.ACTION_REQUIRED}
    assert len(repo.list_bills()) == 1


def test_failed_reset_changes_nothing(repo: Repo, engine: Engine, account: Account) -> None:
    first_id = repo.ensure_database_id()
    repo.ensure_marker(b"marker")
    repo.put_secret(account.id, "session", b"sealed", NOW)
    for event in ("UPDATE ON account", "DELETE ON secret", "DELETE ON meta", "UPDATE ON meta"):
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f"CREATE TRIGGER stop BEFORE {event} BEGIN SELECT RAISE(ABORT, 'disk'); END"
            )
        with pytest.raises(IntegrityError, match="disk"):
            repo.reset_secrets()
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER stop")

        assert repo.get_secret(account.id, "session") == b"sealed"
        assert repo.get_meta("vault-marker") == b"marker"
        assert repo.ensure_database_id() == first_id
        assert [a.state for a in repo.list_accounts()] == [AccountState.NEW]


# Time


def test_timestamps_are_returned_in_utc(repo: Repo, account: Account) -> None:
    bucharest = timezone(timedelta(hours=2))
    repo.put_secret(account.id, "session", b"x", NOW.astimezone(bucharest))

    stored = repo.secret_updated_at(account.id, "session")
    assert stored == NOW and stored is not None and stored.utcoffset() == timedelta(0)


def test_naive_datetimes_are_rejected(repo: Repo, account: Account) -> None:
    run_id = repo.start_run(account.id, NOW)
    repo.save_locations(account.id, [at(bill())], NOW)
    bill_id = repo.list_bills()[0].id
    actions: list[Callable[[], object]] = [
        lambda: repo.save_locations(account.id, [], NAIVE),
        lambda: repo.set_manual_paid(bill_id, True, NAIVE),
        lambda: repo.set_manual_paid(bill_id, False, NAIVE),
        lambda: repo.start_run(account.id, NAIVE),
        lambda: repo.finish_run(run_id, RunOutcome.OK, None, 0, NAIVE),
        lambda: repo.interrupt_open_runs(NAIVE),
        lambda: repo.put_secret(account.id, "session", b"x", NAIVE),
    ]
    for action in actions:
        with pytest.raises(ValueError, match="timezone"):
            action()


# Database


def test_upgrade_from_empty_and_schema_matches_models(engine: Engine) -> None:
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), metadata)

    assert differences == []
    assert {"household", "account", "secret", "location", "bill"} <= set(metadata.tables)
    assert {"check_run", "admin", "web_session", "meta"} <= set(metadata.tables)


def test_opening_twice_is_harmless(tmp_path: Path) -> None:
    first = open_database(tmp_path)
    Repo(first).add_household("Home")
    first.dispose()

    second = open_database(tmp_path)
    assert [h.slug for h in Repo(second).list_households()] == ["home"]
    second.dispose()


def test_migrations_do_not_depend_on_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    engine = open_database(Path("odd %(name)s # dir"))
    assert Repo(engine).list_households() == []
    engine.dispose()


def test_alembic_ini_upgrades_from_the_command_line(tmp_path: Path) -> None:
    ini = Path(__file__).parents[2] / "alembic.ini"
    config = Config(ini)
    url = f"sqlite:///{(tmp_path / 'dev.db').as_posix()}"
    config.set_main_option("sqlalchemy.url", url)

    command.upgrade(config, "head")

    engine = create_engine(url)
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), metadata) == []
    engine.dispose()


def test_every_connection_uses_wal_and_foreign_keys(engine: Engine) -> None:
    with engine.connect() as first, engine.connect() as second:
        for connection in (first, second):
            assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert connection.execute(text("PRAGMA journal_mode")).scalar_one() == "wal"


def test_database_cascades_without_python(tmp_path: Path, repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill())], NOW)

    with closing(sqlite3.connect(tmp_path / "data" / "bill-collector.db")) as raw, raw:
        raw.execute("PRAGMA foreign_keys=ON")
        raw.execute("DELETE FROM account")

    assert repo.list_locations() == [] and repo.list_bills() == []


def test_errors_and_logs_hide_values(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="sqlalchemy")
    table = metadata.tables["household"]
    row = {"id": "x", "name": "very-private-name", "slug": "very-private-slug"}
    with pytest.raises(IntegrityError) as error, engine.begin() as connection:
        connection.execute(insert(table).values(row))
        connection.execute(insert(table).values(row))

    assert "very-private" not in str(error.value)
    assert "very-private" not in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.parametrize("umask", [0o000, 0o022, 0o277])
def test_new_data_is_private(tmp_path: Path, umask: int) -> None:
    previous = os.umask(umask)
    try:
        engine = open_database(tmp_path / "data")
    finally:
        os.umask(previous)
    Repo(engine).add_household("Home")

    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in (tmp_path / "data").iterdir()}
    assert stat.S_IMODE((tmp_path / "data").stat().st_mode) == 0o700
    assert "bill-collector.db-wal" in modes
    assert set(modes.values()) == {0o600}
    engine.dispose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_loose_folder_and_files_are_tightened(tmp_path: Path) -> None:
    running = open_database(tmp_path)
    Repo(running).add_household("Home")
    names = ["bill-collector.db" + suffix for suffix in ("", "-wal", "-shm")]
    tmp_path.chmod(0o750)
    for name in names:
        (tmp_path / name).chmod(0o644)

    open_database(tmp_path).dispose()

    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    assert [stat.S_IMODE((tmp_path / name).stat().st_mode) for name in names] == [0o600] * 3
    running.dispose()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.parametrize(("mode", "warned"), [(0o750, True), (0o700, False)])
def test_folder_of_another_user_is_left_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: int,
    warned: bool,
) -> None:
    tmp_path.chmod(mode)
    someone_else = tmp_path.stat().st_uid + 1
    monkeypatch.setattr(os, "getuid", lambda: someone_else)

    open_database(tmp_path).dispose()

    assert stat.S_IMODE(tmp_path.stat().st_mode) == mode
    records = [r for r in caplog.records if r.name.startswith("bill_collector")]
    assert [r.levelno for r in records] == ([logging.WARNING] if warned else [])
    assert str(tmp_path) not in caplog.text and tmp_path.name not in caplog.text


# Administrator and web sessions


def web_session(name: str = "one", at: datetime = NOW, seen: datetime | None = None) -> WebSession:
    return WebSession(name, "csrf", at, seen or at)


def test_there_is_one_administrator(repo: Repo) -> None:
    assert not repo.has_admin() and repo.admin_password_hash() is None
    assert repo.create_admin("hash", NOW)
    assert not repo.create_admin("other", NOW)
    assert repo.has_admin() and repo.admin_password_hash() == "hash"


def test_simultaneous_administrators_leave_one(repo: Repo) -> None:
    hashes = [f"hash-{n}" for n in range(8)]
    with ThreadPoolExecutor(8) as pool:
        created = list(pool.map(lambda value: repo.create_admin(value, NOW), hashes))
    assert created.count(True) == 1
    assert repo.admin_password_hash() == hashes[created.index(True)]


def test_a_session_is_stored_touched_and_deleted(repo: Repo) -> None:
    repo.create_admin("hash", NOW)
    assert repo.add_session(web_session(), "hash")
    assert repo.get_session("one") == web_session()
    repo.touch_session("one", LATER)
    assert repo.get_session("one") == web_session(seen=LATER)
    repo.delete_session("one")
    assert repo.get_session("one") is None


def test_no_session_for_a_password_that_was_replaced(repo: Repo) -> None:
    assert not repo.add_session(web_session(), "hash")
    repo.create_admin("hash", NOW)
    repo.change_admin_password("new")
    assert not repo.add_session(web_session(), "hash")
    assert repo.get_session("one") is None


def test_changing_or_removing_the_administrator_ends_all_sessions(repo: Repo) -> None:
    with pytest.raises(NotFoundError):
        repo.change_admin_password("new")
    repo.create_admin("hash", NOW)
    repo.add_session(web_session(), "hash")
    repo.change_admin_password("new")
    assert repo.admin_password_hash() == "new" and repo.get_session("one") is None
    repo.add_session(web_session(), "new")
    repo.delete_admin()
    assert not repo.has_admin() and repo.get_session("one") is None


def test_old_sessions_are_deleted(repo: Repo) -> None:
    repo.create_admin("hash", NOW)
    hour = timedelta(hours=1)
    repo.add_session(web_session("created long ago", NOW - hour, NOW + hour), "hash")
    repo.add_session(web_session("unused", NOW, NOW), "hash")
    repo.add_session(web_session("current", NOW, NOW + hour), "hash")
    repo.delete_old_sessions(NOW - hour, NOW)
    left = [name for name in ("created long ago", "unused", "current") if repo.get_session(name)]
    assert left == ["current"]


CRASH = """
import os, sys
from pathlib import Path
from bill_collector.storage.repo import Repo, open_database
Repo(open_database(Path(sys.argv[1]))).add_household("Home")
os._exit(1)
"""


@pytest.fixture
def mapped(tmp_path: Path) -> Iterator[mmap.mmap]:
    """What a crashed process leaves, with its shared memory still in use for a moment."""
    subprocess.run([sys.executable, "-c", CRASH, str(tmp_path / "data")], check=False, timeout=60)
    with (tmp_path / "data" / "bill-collector.db-shm").open("r+b") as file:
        memory = mmap.mmap(file.fileno(), 0)
    yield memory
    memory.close()


def test_opening_waits_for_a_crashed_process_to_let_go(tmp_path: Path, mapped: mmap.mmap) -> None:
    release = threading.Timer(0.5, mapped.close)
    release.start()
    engine = open_database(tmp_path / "data")
    release.join()
    assert [household.name for household in Repo(engine).list_households()] == ["Home"]
    engine.dispose()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to shrink a mapped file")
@pytest.mark.usefixtures("mapped")
def test_opening_does_not_wait_forever(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_module, "_LET_GO_SECONDS", 0.3)
    with pytest.raises(OperationalError, match="disk I/O error"):
        open_database(tmp_path / "data")


# What the owner no longer wants counted


def dismissed(repo: Repo) -> dict[str, str | None]:
    return {place.provider_location_id: place.dismissed for place in repo.list_locations()}


def checked(
    repo: Repo, account: Account, at_: datetime, outcome: RunOutcome = RunOutcome.OK
) -> None:
    run = repo.start_run(account.id, at_)
    repo.finish_run(run, outcome, None, 0, at_)


def test_the_owner_can_stop_counting_and_count_again(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at()], NOW)
    location_id = repo.list_locations()[0].id
    assert repo.set_dismissed(location_id, "location")
    assert dismissed(repo) == {"loc1": "location"}
    assert repo.set_dismissed(location_id, None)
    assert dismissed(repo) == {"loc1": None}
    with pytest.raises(NotFoundError):
        repo.set_dismissed("nothing", None)


def test_what_is_refused_is_not_changed_and_is_judged_under_the_write_lock(
    tmp_path: Path, repo: Repo, account: Account
) -> None:
    repo.save_locations(account.id, [at()], NOW)
    location_id = repo.list_locations()[0].id
    seen = []

    def refuse(records: repo_module.Records) -> bool:
        seen.extend(records.locations)
        database = tmp_path / "data" / "bill-collector.db"
        with (
            closing(sqlite3.connect(database, timeout=0)) as other,
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            other.execute("BEGIN IMMEDIATE")
        return False

    assert not repo.set_dismissed(location_id, "location", refuse)
    assert [place.id for place in seen] == [location_id]
    assert dismissed(repo) == {"loc1": None}


@pytest.mark.parametrize(
    ("what", "report", "left"),
    [
        ("location", at(), None),
        ("location", at(balance=ron(1)), None),
        ("location", at(location="other"), "location"),
        ("balance", at(), "balance"),
        ("balance", at(balance=ron(0)), None),
        ("balance", at(location="other", balance=ron(1)), "balance"),
    ],
)
def test_a_report_ends_a_dismissal_of_what_it_gives_again(
    repo: Repo, account: Account, what: repo_module.Dismissed, report: LocationFacts, left: str
) -> None:
    repo.save_locations(account.id, [at(balance=ron(500))], NOW)
    repo.set_dismissed(repo.list_locations()[0].id, what)
    repo.save_locations(account.id, [report], LATER)
    assert dismissed(repo)["loc1"] == left


def test_the_last_full_report_is_the_last_check_that_ended_ok(repo: Repo, account: Account) -> None:
    assert repo.read_records().full_reports == {}
    checked(repo, account, NOW)
    for later, outcome in enumerate(RunOutcome, start=1):
        if outcome in (RunOutcome.PARTIAL, RunOutcome.FAILED):
            checked(repo, account, NOW + timedelta(hours=later), outcome)
    assert repo.read_records().full_reports == {account.id: NOW}


@pytest.mark.parametrize("outcome", [RunOutcome.OK, RunOutcome.PARTIAL, RunOutcome.FAILED])
def test_a_check_from_before_the_clock_was_set_back_proves_nothing(
    repo: Repo, account: Account, outcome: RunOutcome
) -> None:
    checked(repo, account, LATER)
    checked(repo, account, NOW, outcome)
    expected = {account.id: NOW} if outcome is RunOutcome.OK else {}
    assert repo.read_records().full_reports == expected


def test_a_check_that_ended_before_it_began_proves_nothing(repo: Repo, account: Account) -> None:
    run = repo.start_run(account.id, LATER)
    repo.finish_run(run, RunOutcome.OK, None, 0, NOW)
    assert repo.read_records().full_reports == {}


@pytest.mark.parametrize(
    ("began", "ended"),
    [
        # Before it began, and before the full check did.
        (NOW + timedelta(hours=6), NOW + timedelta(hours=3)),
        # Before it began, though after the full check did.
        (NOW + timedelta(hours=9), NOW + timedelta(hours=8)),
    ],
)
def test_a_later_check_during_which_the_clock_was_set_back_unproves_it(
    repo: Repo, account: Account, began: datetime, ended: datetime
) -> None:
    checked(repo, account, NOW + timedelta(hours=5))
    run = repo.start_run(account.id, began)
    repo.finish_run(run, RunOutcome.PARTIAL, None, 0, ended)
    assert repo.read_records().full_reports == {}


@pytest.mark.parametrize("outcome", [RunOutcome.RUNNING, RunOutcome.INTERRUPTED])
def test_a_later_check_whose_end_tells_nothing_unproves_it(
    repo: Repo, account: Account, outcome: RunOutcome
) -> None:
    checked(repo, account, NOW)
    run = repo.start_run(account.id, LATER)
    if outcome is RunOutcome.INTERRUPTED:
        repo.interrupt_open_runs(LATER)
    assert repo.read_records().full_reports == {}
    # The next full check is evidence again.
    if outcome is RunOutcome.RUNNING:
        repo.finish_run(run, RunOutcome.FAILED, None, 0, LATER)
    checked(repo, account, LATER + timedelta(hours=1))
    assert repo.read_records().full_reports == {account.id: LATER + timedelta(hours=1)}


# --- a bill that the provider now names at another address ---


def moved(repo: Repo, account: Account, *items: LocationFacts, now: datetime = LATER) -> None:
    repo.save_locations(account.id, items, now, unique_bill_ids=True)


def held(repo: Repo) -> dict[tuple[str, str], Bill]:
    places = {item.id: item.provider_location_id for item in repo.list_locations()}
    return {(places[item.location_id], item.provider_bill_id): item for item in repo.list_bills()}


def test_a_moved_bill_keeps_its_history_and_mark(repo: Repo, account: Account) -> None:
    moved(repo, account, at(bill(remaining=ron(100))), at(location="loc2"), now=NOW)
    before = held(repo)["loc1", "b1"]
    repo.set_manual_paid(before.id, True, NOW)
    moved(repo, account, at(), at(bill(remaining=ron(100)), location="loc2"))
    assert list(held(repo)) == [("loc2", "b1")]
    after = held(repo)["loc2", "b1"]
    assert (after.id, after.first_seen, after.last_seen) == (before.id, NOW, LATER)
    assert after.manual_paid_at == NOW


def test_the_usual_rules_apply_to_a_moved_bill(repo: Repo, account: Account) -> None:
    moved(repo, account, at(bill(remaining=ron(100))), now=NOW)
    moved(repo, account, at(bill(remaining=None), location="loc2"))
    kept = held(repo)["loc2", "b1"]
    assert (kept.remaining, kept.remaining_from) == (ron(100), NOW)
    raised = replace(bill(remaining=None), total=ron(20_000))
    moved(repo, account, at(raised), now=LATER + timedelta(days=1))
    back = held(repo)["loc1", "b1"]
    assert (back.remaining, back.total_changed_at) == (None, LATER + timedelta(days=1))


def test_a_bill_also_listed_at_its_old_address_stays(repo: Repo, account: Account) -> None:
    moved(repo, account, at(bill()), now=NOW)
    moved(repo, account, at(bill()), at(bill(), location="loc2"))
    assert sorted(held(repo)) == [("loc1", "b1"), ("loc2", "b1")]


def test_without_unique_ids_nothing_moves(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(bill())], NOW)
    repo.save_locations(account.id, [at(), at(bill(), location="loc2")], LATER)
    assert sorted(held(repo)) == [("loc1", "b1"), ("loc2", "b1")]


def test_a_bill_of_another_account_does_not_move(repo: Repo, account: Account) -> None:
    other = repo.add_account(account.household_id, "simulated", "Other")
    moved(repo, other, at(bill()), now=NOW)
    moved(repo, account, at(bill(), location="loc2"))
    assert sorted(held(repo)) == [("loc1", "b1"), ("loc2", "b1")]


OPEN, NOTHING, UNSAID = ron(100), ron(0), None


@pytest.mark.parametrize(
    ("first", "second", "marked", "left"),
    [
        # Nothing is said this time, so what is stored decides.
        (OPEN, NOTHING, None, (ron(100), False)),
        (NOTHING, OPEN, None, (ron(100), False)),
        (ron(50), OPEN, None, (ron(100), False)),
        (OPEN, UNSAID, None, (ron(100), False)),
        (UNSAID, NOTHING, None, (None, False)),
        (OPEN, NOTHING, "loc1", (ron(100), True)),
        (OPEN, OPEN, "loc1", (ron(100), False)),
        (OPEN, OPEN, "loc2", (ron(100), False)),
        (UNSAID, OPEN, "loc2", (None, False)),
    ],
)
def test_of_two_stored_copies_the_one_that_claims_most_remains(
    repo: Repo,
    account: Account,
    first: Money | None,
    second: Money | None,
    marked: str | None,
    left: tuple[Money | None, bool],
) -> None:
    """Two copies exist only from before the IDs were known to be unique."""
    items = [at(bill(remaining=first)), at(bill(remaining=second), location="loc2")]
    repo.save_locations(account.id, items, NOW)
    if marked:
        repo.set_manual_paid(held(repo)[marked, "b1"].id, True, NOW)
    moved(repo, account, at(), at(bill(), location="loc2"))
    [(where, stored)] = held(repo).items()
    assert where == ("loc2", "b1")
    assert (stored.remaining, stored.manual_paid_at is not None) == left


# --- the balance of the address a bill moved away from ---


def balances(repo: Repo) -> dict[str, tuple[Money | None, datetime | None]]:
    return {
        item.provider_location_id: (item.balance, item.balance_given_at)
        for item in repo.list_locations()
    }


def owed(bill_id: str, minor: int | None, currency: str = "RON") -> BillFacts:
    amount = None if minor is None else Money(minor, currency)
    return replace(bill(bill_id), remaining=amount, total=ron(10_000))


def left_behind(
    repo: Repo,
    account: Account,
    before: LocationFacts,
    *after: LocationFacts,
    mark: bool = False,
) -> Money | None:
    """The balance of the first address after its bill ``b1`` has moved."""
    moved(repo, account, before, now=NOW)
    if mark:
        repo.set_manual_paid(held(repo)["loc1", "b1"].id, True, NOW)
    moved(repo, account, *after)
    balance, given = balances(repo)["loc1"]
    assert given == (LATER if any(a.balance is not None for a in after[1:]) else NOW)
    return balance


GONE = [at(owed("b1", 100), location="loc2", balance=ron(100))]
EMPTY = [at(owed("b1", 100), location="loc2"), at()]


@pytest.mark.parametrize("after", [GONE, EMPTY], ids=["not reported", "without a balance"])
@pytest.mark.parametrize(("balance", "rest"), [(100, 0), (150, 50), (60, 0), (0, 0), (-5, -5)])
def test_a_balance_is_lowered_by_the_bill_that_left(
    repo: Repo, account: Account, after: list[LocationFacts], balance: int, rest: int
) -> None:
    before = at(owed("b1", 100), balance=ron(balance))
    assert left_behind(repo, account, before, *after) == ron(rest)


@pytest.mark.parametrize("mark", [True, False])
def test_what_a_mark_explained_is_taken_off(repo: Repo, account: Account, mark: bool) -> None:
    before = at(owed("b1", 100), balance=ron(150))
    assert left_behind(repo, account, before, *GONE, mark=mark) == ron(50)


@pytest.mark.parametrize(
    ("minor", "mark", "rest"),
    [(None, True, 0), (None, False, 10_000)],
    ids=["marked: its total was explained", "unknown: left alone"],
)
def test_a_bill_of_unknown_amount(
    repo: Repo, account: Account, minor: int | None, mark: bool, rest: int
) -> None:
    before = at(owed("b1", minor), balance=ron(10_000))
    assert left_behind(repo, account, before, *GONE, mark=mark) == ron(rest)


def test_a_balance_in_another_currency_is_left(repo: Repo, account: Account) -> None:
    before = at(owed("b1", 100, "EUR"), balance=ron(100))
    assert left_behind(repo, account, before, *GONE) == ron(100)


def test_a_balance_older_than_the_amount_is_left(repo: Repo, account: Account) -> None:
    moved(repo, account, at(owed("b1", 100), balance=ron(100)), now=NOW - timedelta(days=1))
    moved(repo, account, at(owed("b1", 100)), now=NOW)
    moved(repo, account, *GONE)
    assert balances(repo)["loc1"] == (ron(100), NOW - timedelta(days=1))


def test_a_balance_that_is_given_replaces_the_old_one(repo: Repo, account: Account) -> None:
    before = at(owed("b1", 100), balance=ron(100))
    after = [at(owed("b1", 100), location="loc2"), at(balance=ron(70))]
    assert left_behind(repo, account, before, *after) == ron(70)


def test_a_bill_that_stays_lowers_nothing(repo: Repo, account: Account) -> None:
    before = at(owed("b1", 100), balance=ron(100))
    after = [at(owed("b1", 100), location="loc2"), at(owed("b1", 100))]
    assert left_behind(repo, account, before, *after) == ron(100)


def test_without_unique_ids_no_balance_is_lowered(repo: Repo, account: Account) -> None:
    repo.save_locations(account.id, [at(owed("b1", 100), balance=ron(100))], NOW)
    repo.save_locations(account.id, GONE, LATER)
    assert balances(repo)["loc1"] == (ron(100), NOW)


def test_several_bills_and_a_changed_amount(repo: Repo, account: Account) -> None:
    """What is taken off is what each bill stood for before this report."""
    before = at(owed("b1", 100), owed("b2", 30), owed("b3", 7), balance=ron(200))
    after = at(owed("b1", 500), owed("b2", 0), location="loc2")
    assert left_behind(repo, account, before, after) == ron(70)


def test_the_latest_renewal_is_kept_until_the_account_is_deleted(
    repo: Repo, account: Account
) -> None:
    assert repo.load_renewal(account.id) is None
    repo.save_renewal(account.id, b"first")
    repo.save_renewal(account.id, b"latest")
    assert repo.load_renewal(account.id) == b"latest"
    repo.delete_account(account.id)
    assert repo.load_renewal(account.id) is None
    with pytest.raises(NotFoundError):
        repo.save_renewal(account.id, b"too late")


def test_notes_about_services_and_stops_go_with_their_account_and_a_sign_in(
    repo: Repo, account: Account
) -> None:
    def notes() -> tuple[bool, bool]:
        records = repo.read_records()
        return account.id in records.stopped, account.id in records.other_accounts

    def fail() -> None:
        run = repo.start_run(account.id, NOW)
        why = Stopped("action_required", "other_service")
        repo.finish_run(run, RunOutcome.FAILED, why.category, 0, NOW, stopped=why)

    repo.save_locations(
        account.id, [], NOW, unique_locations=True, service="1", other_accounts=("2",)
    )
    fail()
    assert notes() == (True, True)
    repo.save_sign_in(account.id, {"session": b"sealed"}, NOW)
    assert notes() == (False, True)
    fail()
    repo.delete_account(account.id)
    for name in ("stopped", "others", "service"):
        assert repo.get_meta(f"{name}:{account.id}") is None


def test_a_deleted_secret_does_not_stay_in_the_files(tmp_path: Path) -> None:
    folder = tmp_path / "data"
    sealed = bytes(range(256)) * 40  # more than one page
    engine = open_database(folder)
    repo = Repo(engine)
    home = repo.add_household("Home")
    account = repo.add_account(home.id, "simulated", "Main")
    repo.put_secret(account.id, "session", sealed, NOW)
    engine.dispose()
    assert any(sealed[:64] in path.read_bytes() for path in folder.iterdir())
    engine = open_database(folder)
    Repo(engine).delete_account(account.id)
    engine.dispose()
    assert not any(sealed[:64] in path.read_bytes() for path in folder.iterdir())
