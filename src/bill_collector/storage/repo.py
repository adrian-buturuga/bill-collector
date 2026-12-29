"""All database access.

Calls are synchronous and short. Writes take SQLite's write lock up front, so what a
method reads inside its transaction cannot change before it writes.
"""

import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum, auto
from functools import partial
from itertools import count
from pathlib import Path
from typing import Any, Literal

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    URL,
    ColumnClause,
    ColumnElement,
    Connection,
    Engine,
    RowMapping,
    Select,
    Table,
    and_,
    case,
    delete,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.sql.dml import Delete, Update

from bill_collector.domain.bills import BillFacts, LocationFacts
from bill_collector.domain.money import Money
from bill_collector.storage.backup import BackupError, back_up
from bill_collector.storage.engine import IMMEDIATE, sqlite_engine
from bill_collector.storage.schema import migration_config as migration_config
from bill_collector.storage.tables import (
    UTCDateTime,
    account,
    admin,
    bill,
    check_run,
    household,
    location,
    login_attempt,
    require_aware,
    secret,
    web_session,
)
from bill_collector.storage.tables import meta as meta_table

_DATABASE = "bill-collector.db"
_LET_GO_SECONDS = 5.0
_log = logging.getLogger(__name__)

# Names in the meta table.
VAULT_MARKER = "vault-marker"
DATABASE_ID = "database-id"

SecretKind = Literal["credentials", "session"]
Dismissed = Literal["location", "balance"]


class AccountState(StrEnum):
    """Whether an account can be checked."""

    NEW = auto()
    OK = auto()
    FAILING = auto()
    ACTION_REQUIRED = auto()
    INVALID_CREDENTIALS = auto()


class RunOutcome(StrEnum):
    """How one check of one account ended."""

    RUNNING = auto()
    OK = auto()
    PARTIAL = auto()
    FAILED = auto()
    INTERRUPTED = auto()


class NotFoundError(LookupError):
    """The row to read or change does not exist."""


class DuplicateIdError(ValueError):
    """A snapshot names the same location, or the same bill of one location, twice."""


class LocationRefusedError(Exception):
    """A report is for a service that the account may not have; nothing of it was stored.

    ``changed`` says that the account is bound to another one, and ``holder`` names another
    account of the connector that is bound to the one reported.
    """

    def __init__(self, *, changed: bool, holder: str | None) -> None:
        """Say which of the two, or both."""
        super().__init__()
        self.changed = changed
        self.holder = holder


class HouseholdInUseError(ValueError):
    """A household cannot be deleted while something belongs to it."""


class UpgradeBackupError(Exception):
    """The database could not be copied, so it was not upgraded."""


class NewerDatabaseError(Exception):
    """A database of a later version, which this one cannot open."""


@dataclass(frozen=True, slots=True)
class Household:
    """A group of accounts and locations whose bills are totalled together."""

    id: str
    name: str
    slug: str


@dataclass(frozen=True, slots=True)
class Account:
    """One login at one provider.

    ``last_sign_in_at`` is when the owner last took a step to sign in there, whatever came of it.
    """

    id: str
    short_id: str
    household_id: str
    connector: str
    label: str
    state: AccountState
    last_sign_in_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Location:
    """A service location. ``household_id`` is ``None`` when inherited from the account.

    ``balance_at`` is when the provider last reported the location, with a balance or not.
    Bills of that report have the same ``last_seen``. ``balance`` is the last one given, at
    ``balance_given_at``, which is earlier if the latest report left it out. A kept balance is
    lowered when a bill that it included moves to another location.
    """

    id: str
    account_id: str
    provider_location_id: str
    household_id: str | None
    effective_household_id: str
    label: str = field(repr=False)
    balance: Money | None
    balance_at: datetime | None
    balance_given_at: datetime | None
    dismissed: Dismissed | None = None

    @property
    def balance_from(self) -> datetime | None:
        """When the balance was given, if it is not part of the latest report."""
        kept = self.balance is not None and self.balance_given_at != self.balance_at
        return self.balance_given_at if kept else None


@dataclass(frozen=True, slots=True)
class Bill:
    """A stored bill: what the provider last said about it, and what we know ourselves.

    ``remaining`` was given at ``remaining_given_at``, which is earlier than ``last_seen`` if
    the bill was reported without it since.
    """

    id: str
    location_id: str
    provider_bill_id: str
    number: str | None = field(repr=False)
    issue_date: date | None
    due_date: date | None
    total: Money | None
    remaining: Money | None
    remaining_given_at: datetime | None
    explicitly_paid: bool
    provider_status: str | None
    first_seen: datetime
    last_seen: datetime
    manual_paid_at: datetime | None
    total_changed_at: datetime | None = None

    @property
    def remaining_from(self) -> datetime | None:
        """When the remaining amount was given, if the bill was reported without it since."""
        kept = self.remaining is not None and self.remaining_given_at != self.last_seen
        return self.remaining_given_at if kept else None

    @property
    def facts(self) -> BillFacts:
        """The provider's part, as it was saved."""
        return BillFacts(
            provider_bill_id=self.provider_bill_id,
            number=self.number,
            issue_date=self.issue_date,
            due_date=self.due_date,
            total=self.total,
            remaining=self.remaining,
            explicitly_paid=self.explicitly_paid,
            provider_status=self.provider_status,
        )


@dataclass(frozen=True, slots=True)
class CheckRun:
    """One check of one account."""

    id: str
    account_id: str
    started_at: datetime
    finished_at: datetime | None
    outcome: RunOutcome
    category: str | None
    bills: int


@dataclass(frozen=True, slots=True)
class LoginAttempt:
    """One password sent to a provider."""

    at: datetime
    failed: bool
    seen_ahead_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SecretRecord:
    """An encrypted secret as stored; this layer never sees what is inside."""

    account_id: str
    kind: SecretKind
    sealed: bytes = field(repr=False)
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class WebSession:
    """A signed-in browser. Its token is only known to the browser; this holds the hash."""

    token_hash: str = field(repr=False)
    csrf_token: str = field(repr=False)
    created_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class Stopped:
    """Why the latest check or renewal of an account stopped.

    Fixed keys and the ID of another account only, never anything a provider wrote.
    """

    category: str
    detail: str
    holder: str | None = None


@dataclass(frozen=True, slots=True)
class Records:
    """What the outputs are built from, all read at one moment.

    "Latest" and "last" go by the order in which runs were started, not by their times,
    so that a run recorded while the clock was wrong stops counting at the next one.
    """

    households: list[Household]
    accounts: list[Account]
    locations: list[Location]
    bills: list[Bill]
    # Per account: when its last OK run finished.
    last_success: dict[str, datetime]
    # Per account: the outcome of its last finished run.
    last_outcome: dict[str, RunOutcome]
    # Per account that has one: the category of its last finished, uninterrupted run.
    last_category: dict[str, str | None]
    # Accounts being checked right now.
    running: frozenset[str]
    # Accounts for which a check did not read everything, and no later one has succeeded.
    partial: frozenset[str]
    # Per account: when its last OK run started, unless the clock was set back since then.
    full_reports: dict[str, datetime]
    # The same if a later run that is open or was interrupted did not count against it.
    held_reports: dict[str, datetime]
    # By account: why it stopped, the other billing accounts its login was last said to have,
    # and the services it is bound to.
    stopped: dict[str, Stopped] = field(repr=False)
    other_accounts: dict[str, tuple[str, ...]] = field(repr=False)
    bindings: dict[str, frozenset[str]] = field(repr=False)


def _new_id() -> str:
    return secrets.token_urlsafe(16)


def _slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub("[^a-z0-9]+", "-", plain.lower()).strip("-") or "household"


def _require_unique(ids: Iterable[str], what: str) -> None:
    # Merging the two would silently drop one of them, and with it possibly a debt.
    seen = list(ids)
    if len(seen) != len(set(seen)):
        raise DuplicateIdError(f"the same {what} was given twice")


def _money_columns(prefix: str, amount: Money | None) -> dict[str, Any]:
    return {
        f"{prefix}_minor": None if amount is None else amount.minor,
        f"{prefix}_currency": None if amount is None else amount.currency,
    }


def _money(row: dict[str, Any], prefix: str) -> Money | None:
    """Take the two columns of an amount out of the row and combine them."""
    minor, currency = row.pop(f"{prefix}_minor"), row.pop(f"{prefix}_currency")
    return None if minor is None else Money(minor, currency)


def _account(row: RowMapping) -> Account:
    return Account(**{**row, "state": AccountState(row["state"])})


def _location(row: RowMapping) -> Location:
    values = dict(row)
    return Location(balance=_money(values, "balance"), **values)


def _bill(row: RowMapping) -> Bill:
    values = dict(row)
    return Bill(total=_money(values, "total"), remaining=_money(values, "remaining"), **values)


def _household_query() -> Select[Any]:
    return select(household).order_by(household.c.slug)


def _account_query() -> Select[Any]:
    return select(account).order_by(account.c.label, account.c.id)


def _location_query(account_id: str | None = None) -> Select[Any]:
    effective = func.coalesce(location.c.household_id, account.c.household_id)
    query = (
        select(location, effective.label("effective_household_id"))
        .join(account)
        .order_by(location.c.label, location.c.id)
    )
    return query if account_id is None else query.where(location.c.account_id == account_id)


def _bill_query(account_id: str | None = None) -> Select[Any]:
    query = select(bill).order_by(bill.c.due_date, bill.c.provider_bill_id, bill.c.id)
    if account_id is None:
        return query
    return query.join(location).where(location.c.account_id == account_id)


def _last_runs(connection: Connection, *outcomes: RunOutcome) -> Sequence[RowMapping]:
    """The last started run of each account among those with one of these outcomes."""
    rowid: ColumnClause[int] = literal_column("check_run.rowid")
    newest = (
        select(func.max(rowid))
        .select_from(check_run)
        .where(check_run.c.outcome.in_(outcomes))
        .group_by(check_run.c.account_id)
        .correlate(None)
    )
    return connection.execute(select(check_run).where(rowid.in_(newest))).mappings().all()


def _full_reports(
    connection: Connection, runs: Sequence[RowMapping], *, unfinished_count: bool = True
) -> dict[str, datetime]:
    """When these OK runs started, except where the clock was, or may have been, set back.

    Set back during the run, or during or before a later one, which would date what that one
    saved too early. A later run that is still open or was interrupted has no end that tells,
    so it counts against the run unless ``unfinished_count`` is false.
    """
    later = check_run.alias("later")
    rowid: ColumnClause[int] = literal_column("check_run.rowid")
    later_rowid: ColumnClause[int] = literal_column("later.rowid")
    reasons = [
        later.c.started_at < check_run.c.started_at,
        later.c.finished_at < later.c.started_at,
        later.c.finished_at < check_run.c.started_at,
    ]
    if unfinished_count:
        reasons.append(later.c.outcome.in_((RunOutcome.RUNNING, RunOutcome.INTERRUPTED)))
    doubtful = (
        select(later.c.id)
        .where(
            later.c.account_id == check_run.c.account_id,
            later_rowid > rowid,
            or_(*reasons),
        )
        .exists()
    )
    query = select(check_run.c.id).where(check_run.c.id.in_([run["id"] for run in runs]), ~doubtful)
    held = set(connection.execute(query).scalars())
    return {
        run["account_id"]: run["started_at"]
        for run in runs
        if run["id"] in held and run["finished_at"] >= run["started_at"]
    }


def _read_records(connection: Connection) -> Records:
    def rows(query: Select[Any]) -> Sequence[RowMapping]:
        return connection.execute(query).mappings().all()

    answered = (RunOutcome.OK, RunOutcome.PARTIAL, RunOutcome.FAILED)
    finished = _last_runs(connection, *answered, RunOutcome.INTERRUPTED)
    running = select(check_run.c.account_id).where(check_run.c.outcome == RunOutcome.RUNNING)
    succeeded = _last_runs(connection, RunOutcome.OK)
    # A failed or interrupted check says nothing about what the one before it missed.
    read = _last_runs(connection, RunOutcome.OK, RunOutcome.PARTIAL)
    return Records(
        households=[Household(**row) for row in rows(_household_query())],
        accounts=[_account(row) for row in rows(_account_query())],
        locations=[_location(row) for row in rows(_location_query())],
        bills=[_bill(row) for row in rows(_bill_query())],
        last_success={row["account_id"]: row["finished_at"] for row in succeeded},
        last_outcome={row["account_id"]: RunOutcome(row["outcome"]) for row in finished},
        last_category={
            row["account_id"]: row["category"] for row in _last_runs(connection, *answered)
        },
        running=frozenset(connection.execute(running).scalars()),
        partial=frozenset(
            row["account_id"] for row in read if row["outcome"] == RunOutcome.PARTIAL
        ),
        full_reports=_full_reports(connection, succeeded),
        held_reports=_full_reports(connection, succeeded, unfinished_count=False),
        stopped=_notes(connection, _stopped_key, _stopped),
        other_accounts=_notes(connection, _others_key, _numbers),
        bindings=_bindings(connection),
    )


def _require(connection: Connection, table: Table, row_id: str) -> None:
    query = select(table.c.id).where(table.c.id == row_id)
    if connection.execute(query).first() is None:
        raise NotFoundError(f"no such {table.name}")


def _change_one(connection: Connection, statement: Update | Delete, what: str) -> None:
    if connection.execute(statement).rowcount == 0:
        raise NotFoundError(f"no such {what}")


def _upsert_location(
    connection: Connection, account_id: str, item: LocationFacts, now: datetime
) -> str:
    """Store a location, leaving a chosen household alone, and return its ID.

    No balance means that the provider did not say, so the last one is kept with its time.
    What the owner dismissed counts again once it is reported: the location by any report of
    it, its balance only by one that gives a balance.
    """
    reported: dict[str, Any] = {"label": item.label, "balance_at": now}
    if item.balance is not None:
        reported |= {**_money_columns("balance", item.balance), "balance_given_at": now}
    statement = (
        insert(location)
        .values(
            id=_new_id(),
            account_id=account_id,
            provider_location_id=item.provider_location_id,
            **reported,
        )
        .on_conflict_do_update(
            index_elements=[location.c.account_id, location.c.provider_location_id],
            set_=reported
            | {
                "dismissed": None
                if item.balance is not None
                else case((location.c.dismissed == "balance", location.c.dismissed))
            },
        )
        .returning(location.c.id)
    )
    return str(connection.execute(statement).scalar_one())


def _differs_from(new: Any, minor: Any, currency: Any) -> ColumnElement[bool]:
    """Whether a report names a total other than this amount. None on either side is no change."""
    return and_(
        new.total_minor.is_not(None),
        minor.is_not(None),
        or_(new.total_minor.is_distinct_from(minor), new.total_currency.is_distinct_from(currency)),
    )


def _upsert_bill(connection: Connection, location_id: str, facts: BillFacts, now: datetime) -> None:
    """Store a bill. What the provider did not say this time keeps its last value.

    Except that with another total the owner's mark no longer holds, and without a remaining
    amount neither does the last one: how much is left is unknown until the provider says so.
    When that happened is kept until a remaining amount arrives.
    """
    said: dict[str, Any] = {
        "number": facts.number,
        "issue_date": facts.issue_date,
        "due_date": facts.due_date,
        **_money_columns("total", facts.total),
    }
    reported: dict[str, Any] = {
        **{name: value for name, value in said.items() if value is not None},
        **_money_columns("remaining", facts.remaining),
        "remaining_given_at": None if facts.remaining is None else now,
        "explicitly_paid": facts.explicitly_paid,
        "provider_status": facts.provider_status,
        "last_seen": now,
    }
    statement = insert(bill).values(
        id=_new_id(),
        location_id=location_id,
        provider_bill_id=facts.provider_bill_id,
        first_seen=now,
        **reported,
    )
    if facts.remaining is not None:
        # A manual-paid mark only holds for the remaining amount it was made against.
        same_remaining = and_(
            bill.c.remaining_minor.is_not_distinct_from(statement.excluded.remaining_minor),
            bill.c.remaining_currency.is_not_distinct_from(statement.excluded.remaining_currency),
        )
        other_total = _differs_from(statement.excluded, bill.c.total_minor, bill.c.total_currency)
        holds = and_(same_remaining, not_(other_total))
        reported["manual_paid_at"] = case((holds, bill.c.manual_paid_at))
        reported["total_changed_at"] = None
    else:
        # Without an earlier total, the remaining amount is what a new total differs from.
        new_total = _differs_from(
            statement.excluded,
            func.coalesce(bill.c.total_minor, bill.c.remaining_minor),
            func.coalesce(bill.c.total_currency, bill.c.remaining_currency),
        )
        kept = ["manual_paid_at"]
        if not facts.explicitly_paid:
            kept += ["remaining_minor", "remaining_currency", "remaining_given_at"]
        reported |= {name: case((new_total, None), else_=bill.c[name]) for name in kept}
        # Also when the bill is called paid, which the provider may take back.
        reported["total_changed_at"] = case(
            (new_total, literal(now, UTCDateTime)), else_=bill.c.total_changed_at
        )
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[bill.c.location_id, bill.c.provider_bill_id], set_=reported
        )
    )


def _claim(row: RowMapping) -> tuple[int, int]:
    """How much of a debt a stored bill stands for; the higher, the more would be lost."""
    if row["manual_paid_at"] is not None:
        return 1, 0
    remaining = row["remaining_minor"]
    if remaining is None:
        return (0, 0) if row["explicitly_paid"] else (2, 0)
    return (3, remaining) if remaining > 0 else (0, 0)


def _stood_for(row: RowMapping) -> tuple[Money | None, datetime]:
    """What a balance may include of a stored bill, and when that was last said.

    For one that the owner marked, it is what the mark explains: the total, if what is left is
    not known.
    """
    marked = row["manual_paid_at"] is not None
    name, at = "remaining", row["remaining_given_at"]
    if marked and row["remaining_minor"] is None and not row["explicitly_paid"]:
        name, at = "total", row["last_seen"]
    minor = row[f"{name}_minor"]
    return (None if minor is None else Money(minor, row[f"{name}_currency"])), at


def _take_off_balance(connection: Connection, row: RowMapping) -> None:
    """Lower the kept balance of the location a bill leaves by what the bill stood for.

    Only a balance given no earlier than that amount: an older one may be another debt. The
    time of the balance stays.
    """
    amount, said = _stood_for(row)
    if amount is None or amount.minor <= 0:
        return
    lowered = func.max(location.c.balance_minor - amount.minor, 0)
    connection.execute(
        update(location)
        .where(
            location.c.id == row["location_id"],
            location.c.balance_currency == amount.currency,
            location.c.balance_minor > 0,
            location.c.balance_given_at >= said,
        )
        .values(balance_minor=lowered)
    )


def _move_bills(
    connection: Connection, account_id: str, placed: Sequence[tuple[str, LocationFacts]]
) -> None:
    """Bring every reported bill that is stored elsewhere to the location that names it.

    A location that it leaves, and for which the report gives no balance, no longer counts it
    in the balance that is kept.

    It stays where the report lists it as well. Of two stored copies one remains: the one that
    claims most, then the one with the higher total, the later report, or the one there already.
    """
    listed: defaultdict[str, set[str]] = defaultdict(set)
    for location_id, item in placed:
        for facts in item.bills:
            listed[facts.provider_bill_id].add(location_id)
    given = {location_id for location_id, item in placed if item.balance is not None}
    for location_id, item in placed:
        for facts in item.bills:
            key = facts.provider_bill_id
            stays = listed[key] - {location_id}
            _move_bill(connection, account_id, location_id, key, stays, given)


def _move_bill(
    connection: Connection,
    account_id: str,
    target: str,
    provider_bill_id: str,
    stays: set[str],
    balance_given: set[str],
) -> None:
    query = (
        select(bill)
        .join(location)
        .where(
            location.c.account_id == account_id,
            bill.c.provider_bill_id == provider_bill_id,
            bill.c.location_id.not_in(stays),
        )
    )
    copies = connection.execute(query).mappings().all()
    if not copies:
        return
    kept = max(
        copies,
        key=lambda row: (
            _claim(row),
            -1 if row["total_minor"] is None else row["total_minor"],
            row["last_seen"],
            row["location_id"] == target,
        ),
    )
    for row in copies:
        if row["location_id"] != target and row["location_id"] not in balance_given:
            _take_off_balance(connection, row)
    others = [row["id"] for row in copies if row["id"] != kept["id"]]
    connection.execute(delete(bill).where(bill.c.id.in_(others)))
    connection.execute(update(bill).where(bill.c.id == kept["id"]).values(location_id=target))


def _renewal_key(account_id: str) -> str:
    """The name in the meta table of the note about renewing this account's session."""
    return f"renewal:{account_id}"


def _stopped_key(account_id: str) -> str:
    return f"stopped:{account_id}"


def _others_key(account_id: str) -> str:
    return f"others:{account_id}"


def _service_key(account_id: str) -> str:
    return f"service:{account_id}"


# A provider's ID of one account, as it is kept in a note.
_SERVICE_ID = re.compile(r"[0-9]{1,32}")


def is_service_id(value: object) -> bool:
    """Whether this can be kept as a provider's ID of an account."""
    return isinstance(value, str) and _SERVICE_ID.fullmatch(value) is not None


def _decoded(value: bytes) -> Any:
    """What a note holds, or ``None`` if it cannot be read."""
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _stopped(value: bytes) -> Stopped | None:
    note = _decoded(value)
    if not isinstance(note, dict):
        return None
    category, detail, holder = note.get("category"), note.get("detail"), note.get("holder")
    if not isinstance(category, str) or not isinstance(detail, str):
        return None
    return Stopped(category, detail, holder if isinstance(holder, str) else None)


def _numbers(value: bytes) -> tuple[str, ...] | None:
    note = _decoded(value)
    if not isinstance(note, list) or not all(map(is_service_id, note)):
        return None
    return tuple(note)


def _service(value: bytes) -> str | None:
    note = _decoded(value)
    return note if is_service_id(note) else None


def _notes[T](
    connection: Connection, key: Callable[[str], str], read: Callable[[bytes], T | None]
) -> dict[str, T]:
    """The readable notes of one kind, by account."""
    prefix = key("")
    query = select(meta_table).where(meta_table.c.key.startswith(prefix))
    found = {
        row["key"].removeprefix(prefix): read(row["value"])
        for row in connection.execute(query).mappings()
    }
    return {account_id: note for account_id, note in found.items() if note is not None}


def _note_stop(connection: Connection, account_id: str, stopped: Stopped | None) -> None:
    """Keep why an account stopped, or forget it."""
    key = _stopped_key(account_id)
    if stopped is None:
        connection.execute(delete(meta_table).where(meta_table.c.key == key))
        return
    note = {"category": stopped.category, "detail": stopped.detail, "holder": stopped.holder}
    _upsert_meta(connection, key, json.dumps(note).encode())


def _bindings(connection: Connection) -> dict[str, frozenset[str]]:
    """The services each account is bound to: the one noted, or else its stored locations."""
    found: defaultdict[str, set[str]] = defaultdict(set)
    query = select(location.c.account_id, location.c.provider_location_id)
    for account_id, number in connection.execute(query):
        found[account_id].add(number)
    noted = _notes(connection, _service_key, _service)
    stored = {account_id: frozenset(numbers) for account_id, numbers in found.items()}
    return stored | {account_id: frozenset({number}) for account_id, number in noted.items()}


def _bind(connection: Connection, account_id: str, service: str) -> None:
    """Bind an account to the service it reported, or raise :class:`LocationRefusedError`."""
    connector = select(account.c.connector).where(account.c.id == account_id).scalar_subquery()
    others = select(account.c.id).where(
        account.c.connector == connector, account.c.id != account_id
    )
    bindings = _bindings(connection)
    holder = next(
        (
            other
            for other in connection.execute(others.order_by(account.c.id)).scalars()
            if service in bindings.get(other, ())
        ),
        None,
    )
    changed = service not in bindings.get(account_id, (service,))
    if changed or holder is not None:
        raise LocationRefusedError(changed=changed, holder=holder)
    _upsert_meta(connection, _service_key(account_id), json.dumps(service).encode())


def _upsert_secret(connection: Connection, record: SecretRecord) -> None:
    _require(connection, account, record.account_id)
    changed = {"sealed": record.sealed, "updated_at": record.updated_at}
    connection.execute(
        insert(secret)
        .values(account_id=record.account_id, kind=record.kind, **changed)
        .on_conflict_do_update(index_elements=[secret.c.account_id, secret.c.kind], set_=changed)
    )


def _upsert_meta(connection: Connection, key: str, value: bytes) -> None:
    connection.execute(
        insert(meta_table)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[meta_table.c.key], set_={"value": value})
    )


def _meta_value(connection: Connection, key: str) -> bytes | None:
    query = select(meta_table.c.value).where(meta_table.c.key == key)
    value: bytes | None = connection.execute(query).scalar_one_or_none()
    return value


def _has_secrets(connection: Connection) -> bool:
    return connection.execute(select(secret.c.account_id).limit(1)).first() is not None


def _new_database_id() -> bytes:
    return secrets.token_hex(16).encode()


def _secret_is(account_id: str, kind: SecretKind) -> ColumnElement[bool]:
    return and_(secret.c.account_id == account_id, secret.c.kind == kind)


class Repo:
    """Reads and writes of everything the application stores."""

    def __init__(self, engine: Engine) -> None:
        """Use an engine made by :func:`open_database`."""
        self._engine = engine
        self._writer = engine.execution_options(**{IMMEDIATE: True})

    def _rows(self, query: Any) -> Sequence[RowMapping]:
        with self._engine.connect() as connection:
            return connection.execute(query).mappings().all()

    def _scalar(self, query: Any) -> Any:
        with self._engine.connect() as connection:
            return connection.execute(query).scalar_one_or_none()

    def read_records(self) -> Records:
        """Everything the outputs show, in one transaction, so that nothing is half new."""
        with self._engine.connect() as connection:
            return _read_records(connection)

    # Households

    def add_household(self, name: str) -> Household:
        """Create a household with a slug no other household has."""
        with self._writer.begin() as connection:
            taken = set(connection.execute(select(household.c.slug)).scalars())
            base = slug = _slug(name)
            number = 1
            while slug in taken:
                number += 1
                slug = f"{base}-{number}"
            created = Household(_new_id(), name, slug)
            connection.execute(
                insert(household).values(id=created.id, name=created.name, slug=created.slug)
            )
        return created

    def list_households(self) -> list[Household]:
        """All households, by slug."""
        return [Household(**row) for row in self._rows(_household_query())]

    def delete_household(self, household_id: str) -> None:
        """Delete an unused household; raise :class:`HouseholdInUseError` otherwise."""
        try:
            with self._writer.begin() as connection:
                connection.execute(delete(household).where(household.c.id == household_id))
        except IntegrityError:
            raise HouseholdInUseError("household is in use by an account or location") from None

    # Accounts

    def add_account(self, household_id: str, connector: str, label: str) -> Account:
        """Create an account in state ``new``."""
        created = Account(
            id=_new_id(),
            short_id=secrets.token_urlsafe(6),
            household_id=household_id,
            connector=connector,
            label=label,
            state=AccountState.NEW,
        )
        with self._writer.begin() as connection:
            _require(connection, household, household_id)
            connection.execute(
                insert(account).values(
                    id=created.id,
                    short_id=created.short_id,
                    household_id=created.household_id,
                    connector=created.connector,
                    label=created.label,
                    state=created.state,
                )
            )
        return created

    def list_accounts(self) -> list[Account]:
        """All accounts, by label."""
        return [_account(row) for row in self._rows(_account_query())]

    def delete_account(self, account_id: str) -> None:
        """Delete an account with its secrets, locations, bills and runs."""
        with self._writer.begin() as connection:
            connection.execute(delete(account).where(account.c.id == account_id))
            names = (_renewal_key, _stopped_key, _others_key, _service_key)
            keys = [key(account_id) for key in names]
            connection.execute(delete(meta_table).where(meta_table.c.key.in_(keys)))

    def set_state(
        self, account_id: str, state: AccountState, *, stopped: Stopped | None = None
    ) -> None:
        """Change the state of an account, and keep why it stopped, if that is given."""
        statement = update(account).where(account.c.id == account_id).values(state=state)
        with self._writer.begin() as connection:
            _change_one(connection, statement, "account")
            if stopped is not None:
                _note_stop(connection, account_id, stopped)

    def begin_sign_in(
        self, account_id: str, now: datetime, *, state: AccountState | None = None
    ) -> None:
        """Record that a guided sign-in contacts the provider, and set the state, if one is given.

        To be called before anything is sent, so that this holds even if the result gets lost.
        """
        require_aware(now)
        changed = {"last_sign_in_at": now} | ({} if state is None else {"state": state})
        statement = update(account).where(account.c.id == account_id).values(changed)
        with self._writer.begin() as connection:
            _change_one(connection, statement, "account")

    # Locations and bills

    def assign_location(self, location_id: str, household_id: str | None) -> None:
        """Put a location in a household; ``None`` makes it follow its account again."""
        statement = (
            update(location).where(location.c.id == location_id).values(household_id=household_id)
        )
        with self._writer.begin() as connection:
            if household_id is not None:
                _require(connection, household, household_id)
            _change_one(connection, statement, "location")

    def save_locations(
        self,
        account_id: str,
        items: Sequence[LocationFacts],
        now: datetime,
        *,
        unique_bill_ids: bool = False,
        unique_locations: bool = False,
        service: str | None = None,
        other_accounts: Sequence[str] | None = None,
    ) -> None:
        """Store what a provider reported, all or nothing.

        Locations and bills that are not reported keep their last state, and so do the
        balance, amounts and dates that a report leaves out. With ``unique_bill_ids`` a bill
        named at a location and no longer at the one where it is stored moves there.

        With ``unique_locations`` the report is for the one ``service``, which it must name,
        and the account is bound to it. Nothing is stored, and :class:`LocationRefusedError`
        raised, if the account is bound to another one or another account of the connector to
        this one. ``other_accounts`` are then remembered, unless they are ``None``: the
        provider did not tell.
        """
        require_aware(now)
        _require_unique((item.provider_location_id for item in items), "location")
        for item in items:
            _require_unique((facts.provider_bill_id for facts in item.bills), "bill")
        with self._writer.begin() as connection:
            _require(connection, account, account_id)
            if unique_locations:
                if service is None:
                    raise ValueError("a report without the service it was read for")
                _bind(connection, account_id, service)
                if other_accounts is not None:
                    value = json.dumps(list(other_accounts)).encode()
                    _upsert_meta(connection, _others_key(account_id), value)
            placed = [(_upsert_location(connection, account_id, item, now), item) for item in items]
            if unique_bill_ids:
                _move_bills(connection, account_id, placed)
            for location_id, item in placed:
                for facts in item.bills:
                    _upsert_bill(connection, location_id, facts, now)

    def set_dismissed(
        self,
        location_id: str,
        what: Dismissed | None,
        allowed: Callable[[Records], bool] | None = None,
    ) -> bool:
        """Stop counting a location or its balance, or with ``None`` count both again.

        ``allowed`` judges what is stored at the moment of the write, so that no check can
        come between. ``False``, changing nothing, if it says no.
        """
        statement = update(location).where(location.c.id == location_id).values(dismissed=what)
        with self._writer.begin() as connection:
            _require(connection, location, location_id)
            if allowed is not None and not allowed(_read_records(connection)):
                return False
            connection.execute(statement)
        return True

    def set_manual_paid(self, bill_id: str, paid: bool, now: datetime) -> None:
        """Set or remove the owner's own "paid" mark on a bill."""
        require_aware(now)
        statement = (
            update(bill).where(bill.c.id == bill_id).values(manual_paid_at=now if paid else None)
        )
        with self._writer.begin() as connection:
            _change_one(connection, statement, "bill")

    def list_locations(self, account_id: str | None = None) -> list[Location]:
        """Locations of one account or of all, with the household each counts towards."""
        return [_location(row) for row in self._rows(_location_query(account_id))]

    def list_bills(self, account_id: str | None = None) -> list[Bill]:
        """Bills of one account or of all, by due date."""
        return [_bill(row) for row in self._rows(_bill_query(account_id))]

    # Check runs

    def start_run(self, account_id: str, now: datetime) -> str:
        """Record that a check began and return its ID."""
        require_aware(now)
        run_id = _new_id()
        with self._writer.begin() as connection:
            _require(connection, account, account_id)
            connection.execute(
                insert(check_run).values(
                    id=run_id,
                    account_id=account_id,
                    started_at=now,
                    outcome=RunOutcome.RUNNING,
                    bills=0,
                )
            )
        return run_id

    def finish_run(
        self,
        run_id: str,
        outcome: RunOutcome,
        category: str | None,
        bills: int,
        now: datetime,
        *,
        state: AccountState | None = None,
        stopped: Stopped | None = None,
        keep_stopped: bool = False,
    ) -> None:
        """Close an open run and, in the same transaction, set the state of its account.

        ``stopped`` replaces why the account stopped, ``None`` included; an interrupted run
        says nothing about that, and with ``keep_stopped`` neither does this one.
        """
        require_aware(now)
        if outcome is RunOutcome.RUNNING:
            raise ValueError("a finished run cannot be running")
        statement = (
            update(check_run)
            .where(check_run.c.id == run_id, check_run.c.finished_at.is_(None))
            .values(finished_at=now, outcome=outcome, category=category, bills=bills)
        )
        owner = select(check_run.c.account_id).where(check_run.c.id == run_id)
        with self._writer.begin() as connection:
            _change_one(connection, statement, "open run")
            if state is not None:
                connection.execute(
                    update(account)
                    .where(account.c.id == owner.scalar_subquery())
                    .values(state=state)
                )
            if outcome is not RunOutcome.INTERRUPTED and not keep_stopped:
                _note_stop(connection, connection.execute(owner).scalar_one(), stopped)

    def interrupt_open_runs(self, now: datetime) -> int:
        """Close runs left open by a stopped process and return how many there were."""
        require_aware(now)
        statement = (
            update(check_run)
            .where(check_run.c.finished_at.is_(None))
            .values(finished_at=now, outcome=RunOutcome.INTERRUPTED)
        )
        with self._writer.begin() as connection:
            return connection.execute(statement).rowcount

    def list_runs(self, account_id: str, limit: int) -> list[CheckRun]:
        """The latest runs of an account, newest first."""
        query = (
            select(check_run)
            .where(check_run.c.account_id == account_id)
            .order_by(check_run.c.started_at.desc(), literal_column("check_run.rowid").desc())
            .limit(limit)
        )
        return [
            CheckRun(**{**row, "outcome": RunOutcome(row["outcome"])}) for row in self._rows(query)
        ]

    # Sign-ins

    def add_login_attempt(self, account_id: str, now: datetime, *, older_than: datetime) -> None:
        """Add one, and delete those of the account made at ``older_than`` or before."""
        require_aware(now)
        with self._writer.begin() as connection:
            _require(connection, account, account_id)
            old = and_(login_attempt.c.account_id == account_id, login_attempt.c.at <= older_than)
            connection.execute(delete(login_attempt).where(old))
            connection.execute(
                insert(login_attempt).values(account_id=account_id, at=now, failed=False)
            )

    def list_login_attempts(self, account_id: str) -> list[LoginAttempt]:
        """Those of an account, in the order in which they were made."""
        query = (
            select(login_attempt.c.at, login_attempt.c.failed, login_attempt.c.seen_ahead_at)
            .where(login_attempt.c.account_id == account_id)
            .order_by(login_attempt.c.id)
        )
        return [LoginAttempt(**row) for row in self._rows(query)]

    def see_login_attempts_ahead(self, now: datetime) -> None:
        """Note ``now`` on those later than it that have no note, or a later one.

        Those no longer later than ``now`` lose their note.
        """
        seen = login_attempt.c.seen_ahead_at
        statement = (
            update(login_attempt)
            .where(login_attempt.c.at > now, or_(seen.is_(None), seen > now))
            .values(seen_ahead_at=now)
        )
        caught_up = (
            update(login_attempt)
            .where(login_attempt.c.at <= now, seen.is_not(None))
            .values(seen_ahead_at=None)
        )
        with self._writer.begin() as connection:
            connection.execute(statement)
            connection.execute(caught_up)

    def fail_last_login_attempt(self, account_id: str) -> None:
        """Mark the last one made for an account as failed, if there is one."""
        last = select(func.max(login_attempt.c.id)).where(login_attempt.c.account_id == account_id)
        statement = (
            update(login_attempt)
            .where(login_attempt.c.id == last.scalar_subquery())
            .values(failed=True)
        )
        with self._writer.begin() as connection:
            connection.execute(statement)

    def clear_login_failures(self, account_id: str) -> None:
        """Mark none of an account as failed."""
        statement = (
            update(login_attempt)
            .where(login_attempt.c.account_id == account_id)
            .values(failed=False)
        )
        with self._writer.begin() as connection:
            connection.execute(statement)

    def delete_login_attempts(self, account_id: str) -> None:
        """Forget those of an account."""
        statement = delete(login_attempt).where(login_attempt.c.account_id == account_id)
        with self._writer.begin() as connection:
            connection.execute(statement)

    # Secrets and meta

    def save_renewal(self, account_id: str, note: bytes) -> None:
        """Keep what is to be known about the latest renewal of the session of an account."""
        with self._writer.begin() as connection:
            _require(connection, account, account_id)
            _upsert_meta(connection, _renewal_key(account_id), note)

    def load_renewal(self, account_id: str) -> bytes | None:
        """What was last kept about a renewal, if anything."""
        with self._engine.connect() as connection:
            return _meta_value(connection, _renewal_key(account_id))

    def put_secret(self, account_id: str, kind: SecretKind, sealed: bytes, now: datetime) -> None:
        """Store or replace one encrypted secret."""
        require_aware(now)
        with self._writer.begin() as connection:
            _upsert_secret(connection, SecretRecord(account_id, kind, sealed, now))

    def get_secret(self, account_id: str, kind: SecretKind) -> bytes | None:
        """The encrypted secret, if there is one."""
        query = select(secret.c.sealed).where(_secret_is(account_id, kind))
        sealed: bytes | None = self._scalar(query)
        return sealed

    def secret_updated_at(self, account_id: str, kind: SecretKind) -> datetime | None:
        """When the secret was last stored."""
        query = select(secret.c.updated_at).where(_secret_is(account_id, kind))
        updated_at: datetime | None = self._scalar(query)
        return updated_at

    def list_secrets(self) -> list[SecretRecord]:
        """Every encrypted secret, for key rotation."""
        query = select(secret).order_by(secret.c.account_id, secret.c.kind)
        return [SecretRecord(**row) for row in self._rows(query)]

    def save_sign_in(
        self, account_id: str, sealed: Mapping[SecretKind, bytes], now: datetime
    ) -> None:
        """Store the secrets of a sign-in and set the account to ``new``, all or nothing.

        Why the account stopped before is forgotten.
        """
        require_aware(now)
        statement = update(account).where(account.c.id == account_id).values(state=AccountState.NEW)
        with self._writer.begin() as connection:
            _change_one(connection, statement, "account")
            _note_stop(connection, account_id, None)
            for kind, value in sealed.items():
                _upsert_secret(connection, SecretRecord(account_id, kind, value, now))

    def replace_secrets(self, items: Sequence[SecretRecord], meta: Mapping[str, bytes]) -> None:
        """Write secrets and meta values in one transaction."""
        for record in items:
            require_aware(record.updated_at)
        with self._writer.begin() as connection:
            for record in items:
                _upsert_secret(connection, record)
            for key, value in meta.items():
                _upsert_meta(connection, key, value)

    def get_meta(self, key: str) -> bytes | None:
        """A stored application value."""
        with self._engine.connect() as connection:
            return _meta_value(connection, key)

    def set_meta(self, key: str, value: bytes) -> None:
        """Store or replace an application value."""
        with self._writer.begin() as connection:
            _upsert_meta(connection, key, value)

    def ensure_marker(self, sealed: bytes) -> bytes | None:
        """Store the vault marker unless there is one, and return the one in force.

        ``None``, with nothing stored, if there are secrets but no marker.
        """
        with self._writer.begin() as connection:
            stored = _meta_value(connection, VAULT_MARKER)
            if stored is not None:
                return stored
            if _has_secrets(connection):
                return None
            _upsert_meta(connection, VAULT_MARKER, sealed)
        return sealed

    def ensure_database_id(self) -> str | None:
        """The random ID of this database, created on first use.

        ``None``, with nothing stored, if there is a marker or a secret but no ID.
        """
        with self._writer.begin() as connection:
            stored = _meta_value(connection, DATABASE_ID)
            if stored is None:
                if _has_secrets(connection) or _meta_value(connection, VAULT_MARKER) is not None:
                    return None
                stored = _new_database_id()
                _upsert_meta(connection, DATABASE_ID, stored)
        return stored.decode()

    def reset_secrets(self) -> None:
        """Forget every secret and the key they were sealed with; bills are kept.

        The new database ID makes the vault start over with a new keychain entry. The
        application must be stopped.
        """
        with self._writer.begin() as connection:
            connection.execute(delete(secret))
            connection.execute(delete(meta_table).where(meta_table.c.key == VAULT_MARKER))
            _upsert_meta(connection, DATABASE_ID, _new_database_id())
            connection.execute(update(account).values(state=AccountState.ACTION_REQUIRED))

    # Administrator and web sessions

    def has_admin(self) -> bool:
        """Whether the administrator has been set up."""
        return self.admin_password_hash() is not None

    def admin_password_hash(self) -> str | None:
        """The hash of the administrator's password, if there is an administrator."""
        password_hash: str | None = self._scalar(select(admin.c.password_hash))
        return password_hash

    def create_admin(self, password_hash: str, now: datetime) -> bool:
        """Create the administrator; ``False``, changing nothing, if there is one already."""
        require_aware(now)
        statement = (
            insert(admin)
            .values(id=1, password_hash=password_hash, created_at=now)
            .on_conflict_do_nothing()
        )
        with self._writer.begin() as connection:
            return connection.execute(statement).rowcount == 1

    def change_admin_password(self, password_hash: str) -> None:
        """Replace the password and end every session."""
        with self._writer.begin() as connection:
            _change_one(connection, update(admin).values(password_hash=password_hash), "admin")
            connection.execute(delete(web_session))

    def delete_admin(self) -> None:
        """Remove the administrator and end every session, so that setup starts again."""
        with self._writer.begin() as connection:
            connection.execute(delete(admin))
            connection.execute(delete(web_session))

    def add_session(self, session: WebSession, password_hash: str) -> bool:
        """Store a session opened with this password.

        ``False``, storing nothing, if the password was changed since it was checked.
        """
        require_aware(session.created_at)
        require_aware(session.last_seen_at)
        with self._writer.begin() as connection:
            current = connection.execute(select(admin.c.password_hash)).scalar_one_or_none()
            if current != password_hash:
                return False
            connection.execute(
                insert(web_session).values(
                    token_hash=session.token_hash,
                    csrf_token=session.csrf_token,
                    created_at=session.created_at,
                    last_seen_at=session.last_seen_at,
                )
            )
        return True

    def get_session(self, token_hash: str) -> WebSession | None:
        """The session with this token hash, expired or not."""
        rows = self._rows(select(web_session).where(web_session.c.token_hash == token_hash))
        return WebSession(**rows[0]) if rows else None

    def touch_session(self, token_hash: str, now: datetime) -> None:
        """Record that a session was used; nothing happens if it has ended meanwhile."""
        require_aware(now)
        with self._writer.begin() as connection:
            connection.execute(
                update(web_session)
                .where(web_session.c.token_hash == token_hash)
                .values(last_seen_at=now)
            )

    def delete_session(self, token_hash: str) -> None:
        """End one session."""
        with self._writer.begin() as connection:
            connection.execute(delete(web_session).where(web_session.c.token_hash == token_hash))

    def delete_old_sessions(self, created_until: datetime, seen_until: datetime) -> None:
        """Delete sessions created, or last used, at or before these moments."""
        require_aware(created_until)
        require_aware(seen_until)
        old = or_(
            web_session.c.created_at <= created_until, web_session.c.last_seen_at <= seen_until
        )
        with self._writer.begin() as connection:
            connection.execute(delete(web_session).where(old))


def _tighten_folder(folder: Path) -> None:
    """Make our own folder private; another user's, such as a mounted volume, is left."""
    if sys.platform == "win32":
        return
    status = folder.stat()
    if status.st_uid == os.getuid():
        folder.chmod(0o700)
    elif status.st_mode & 0o077:
        _log.warning("data folder belongs to another user and is open to others; mode unchanged")


def private_folder(data_dir: Path) -> Path:
    """Create the data folder for its owner only (Windows ignores modes)."""
    folder = data_dir.resolve()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _tighten_folder(folder)
    return folder


def database_path(data_dir: Path) -> Path:
    """Where the database is, whether it exists or not."""
    return data_dir.resolve() / _DATABASE


def _private_database_file(data_dir: Path) -> Path:
    """Create the folder and file readable by their owner only.

    SQLite gives new WAL files the mode of the database file; leftover ones are tightened.
    """
    path = private_folder(data_dir) / _DATABASE
    path.touch(mode=0o600)
    path.chmod(0o600)
    for suffix in ("-wal", "-shm"):
        with suppress(FileNotFoundError):
            path.with_name(_DATABASE + suffix).chmod(0o600)
    return path


def require_known_revision(database: Path) -> None:
    """Raise :class:`NewerDatabaseError` if this version could not open the database."""
    with closing(sqlite3.connect(database)) as raw:
        found = raw.execute("SELECT version_num FROM alembic_version").fetchone()
    scripts = ScriptDirectory.from_config(migration_config())
    if found[0] not in {script.revision for script in scripts.walk_revisions()}:
        raise NewerDatabaseError


def _connect_first(engine: Engine) -> None:
    """Connect, giving a process that just crashed a moment to let go of the database.

    Windows refuses to shrink SQLite's shared memory while a dying process still maps it.
    Nothing has been changed at that point, so trying again is safe.
    """
    deadline = time.monotonic() + _LET_GO_SECONDS
    while True:
        try:
            engine.connect().close()
        except OperationalError as error:
            name = getattr(error.orig, "sqlite_errorname", None)
            if name != "SQLITE_IOERR_TRUNCATE" or time.monotonic() >= deadline:
                raise
        else:
            return
        time.sleep(0.05)


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _copy_names(revision: str) -> Iterator[str]:
    """Names for the copy of a database at this revision, the plainest first."""
    stem = f"{Path(_DATABASE).stem}.before-{revision}"
    yield f"{stem}.db"
    stamped = f"{stem}.{_timestamp()}"
    yield f"{stamped}.db"
    for number in count(2):
        yield f"{stamped}-{number}.db"


def _copy_beside(database: Path, revision: str) -> Path:
    """Keep this state of the database in a copy beside it and return the copy.

    No copy is added if an earlier one of this revision has the same content, or starts that
    fail again and again would fill the disk. Earlier copies are never replaced.
    """
    earlier = sorted(database.parent.glob(f"{database.stem}.before-{revision}*.db"))
    names = _copy_names(revision)
    while True:
        try:
            return back_up(database, database.with_name(next(names)), unless_in=earlier)
        except FileExistsError:
            continue
        except (BackupError, OSError) as error:
            raise UpgradeBackupError("no copy of the database could be made") from error


def partial_upgrade_copies(data_dir: Path) -> list[Path]:
    """What a start that was killed while it copied the database left; it holds its data."""
    return sorted(data_dir.resolve().glob(f".{Path(_DATABASE).stem}.before-*.tmp"))


def _copy_if_older(
    connection: Connection, config: Config, database: Path, on_copy: Callable[[Path], None] | None
) -> None:
    """Copy a database that an earlier version left, before it is changed."""
    found = MigrationContext.configure(connection).get_current_revision()
    scripts = ScriptDirectory.from_config(config)
    # Not a new database, which has no revision, nor one of a later version, which is refused.
    earlier = {script.revision for script in scripts.walk_revisions()}
    if found in earlier - {scripts.get_current_head()}:
        kept = _copy_beside(database, str(found))
        if on_copy is not None:
            on_copy(kept)


def open_database(data_dir: Path, *, on_copy: Callable[[Path], None] | None = None) -> Engine:
    """Open the database in ``data_dir``, creating and migrating it as needed.

    A database of an earlier version is first copied to ``bill-collector.before-<revision>.db``
    beside it, and ``on_copy`` is told which file holds it. Raises :class:`UpgradeBackupError`,
    with nothing changed, if that fails.
    """
    database = _private_database_file(data_dir)
    engine = sqlite_engine(URL.create("sqlite", database=str(database)))
    config = migration_config()
    config.attributes["before_upgrade"] = partial(
        _copy_if_older, config=config, database=database, on_copy=on_copy
    )
    try:
        _connect_first(engine)
        with engine.execution_options(**{IMMEDIATE: True}).connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    except BaseException:
        engine.dispose()
        raise
    return engine
