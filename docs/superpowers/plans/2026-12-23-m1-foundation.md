# M1 Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A secure, running bill collector with a dashboard and a simulated provider, plus evidence of whether PPC and Engie can be collected.

**Architecture:** One asyncio process. Connectors return snapshots; a runner stores them in SQLite; a read service feeds a server-rendered dashboard. Connectors never see the database, and outputs never contact providers.

**Tech Stack:** Python 3.13, uv, FastAPI, httpx, Pydantic, SQLAlchemy, Alembic, SQLite, Jinja, HTMX, cryptography, keyring, argon2-cffi, filelock, pytest, Hypothesis, nox.

**Spec:** `docs/superpowers/specs/2026-12-23-bill-collector-design.md`

**Not in M1:** real connectors (M2, M4, M5), Prometheus, REST API, API tokens and MQTT (M3). Each milestone gets its own plan.

## Global Constraints

- Python `>=3.13`; package `bill_collector` in `src/`; command `bill-collector`; must work on Windows and Linux.
- Money is integer minor units plus currency. No floats. Currencies are never added together.
- "Today" is evaluated in `Europe/Bucharest`. Stored timestamps are UTC.
- Read-only towards providers. CI and automated tests never contact a provider.
- Secrets, response bodies, headers, addresses and bill numbers are never logged.
- An unknown amount is never shown as 0 or paid.
- Function complexity at most 10. Coverage at least 85% overall; 95% for `vault.py` and `domain/`.
- No external assets in the dashboard. Interface text in English and Romanian.
- Default listen address `127.0.0.1`.
- MIT licence. Nothing copied from `cnecrea/*` or `nightfitth/facturi-romania`.
- Database calls are synchronous and short; no network call happens inside a transaction.
- `uv` is not on PATH on the owner's machine: read every `uv ...` command as `python -m uv ...`.
- Linux-only behaviour is tested in a local `python:3.13-slim` container, since development is on Windows.
- `uv run nox` passes before every commit. Commit messages end with the session's required attribution line.

## Review Focus

Inputs the spec implies but does not spell out. Each has a test in the named task.

1. A bill due **today** is not overdue, including just after midnight in Bucharest when UTC is still yesterday (Task 2).
2. An overpaid bill or negative balance counts as paid and never reduces other amounts due (Task 2).
3. An unpaid bill **without a due date** counts as Outstanding rather than vanishing (Task 2).
4. If the app stops during a check, the run is closed as interrupted at startup and the account is not stuck (Task 7).
5. Household names with diacritics or duplicates, such as `Părinți`, get valid unique slugs (Task 3).

## File Structure

```
pyproject.toml  noxfile.py  uv.lock  alembic.ini  Dockerfile  compose.yaml
src/bill_collector/
  config.py            settings from environment
  domain/money.py      Money
  domain/bills.py      facts, status, totals
  storage/tables.py    SQLAlchemy tables
  storage/repo.py      all database access
  storage/migrations/  Alembic
  vault.py             encryption, key loading, rotation
  logs.py              allowlist logging
  connectors/base.py   contract, errors
  connectors/http.py   host-restricted client
  connectors/registry.py
  connectors/simulated.py
  runner.py            one check for one account
  scheduler.py         when checks happen
  overview.py          read service
  web/                 app.py auth.py pages.py signin.py templates/ static/ i18n/
  cli.py
tools/discovery/       shape.py ppc.py engie.py
tests/                 mirrors src/
docs/                  user docs, security/, threat-model.md
.github/workflows/     ci.yml nightly.yml release.yml
```

---

### Task 1: Project skeleton and local quality gate

**Files:** Create `pyproject.toml`, `noxfile.py`, `.gitignore`, `.gitattributes`, `LICENSE`, `README.md`, `src/bill_collector/__init__.py`, `src/bill_collector/config.py`, `mkdocs.yml` (minimal, excludes `docs/superpowers`), `docs/index.md`, `tests/test_config.py`

**Interfaces:**
- Produces: `Settings` (pydantic-settings, prefix `BILL_COLLECTOR_`) with `data_dir: Path`, `key_file: Path | None = None`, `host: str = "127.0.0.1"`, `port: int = 8080`, `public_url: str = "http://localhost:8080"`, `allowed_hosts: list[str] = ["localhost", "127.0.0.1"]`, `trusted_proxies: list[str] = []`, `window_start: time = 06:00`, `window_end: time = 09:00`, `enable_simulated: bool = False`. `data_dir` defaults to the per-user folder from `platformdirs`.

- [ ] **Step 1:** Run `git init -b main`, then commit the existing `docs/` as `docs: add design and M1 plan`. Create branch `m1-foundation`.
- [ ] **Step 2:** Install uv with `python -m pip install --user uv`. Create `pyproject.toml` with the stack above, then run `uv sync`. Expected: `uv.lock` exists and Python 3.13 is used.
- [ ] **Step 3:** Write failing tests:

```python
def test_defaults_are_local_only():
    s = Settings(_env_file=None)
    assert s.host == "127.0.0.1" and s.enable_simulated is False

def test_key_file_inside_data_dir_is_rejected(tmp_path):
    with pytest.raises(ValidationError, match="outside the data directory"):
        Settings(data_dir=tmp_path, key_file=tmp_path / "key")

def test_window_must_be_ordered():
    with pytest.raises(ValidationError):
        Settings(window_start=time(9), window_end=time(6))
```

- [ ] **Step 4:** Run `uv run pytest tests/test_config.py`. Expected: FAIL (import error). Implement `Settings`. Expected: PASS.
- [ ] **Step 5:** Create nox sessions, all run by default: `lint` (ruff check with `E,F,B,S,C90,UP,SIM,ASYNC,DTZ,D1` and max complexity 10; ruff format check), `types` (mypy strict), `tests` (coverage limits from Global Constraints), `security` (bandit at medium or higher, pip-audit), `docs` (mkdocs strict). Docstring rules are disabled for `tests/` and migrations. The 95% limits apply once the files exist. Sessions reuse the uv environment and may run in parallel.
- [ ] **Step 6:** Run `uv run nox`. Expected: all pass. Commit `chore: project skeleton and quality gate`.

### Task 2: Money, status and totals

**Files:** Create `src/bill_collector/domain/money.py`, `src/bill_collector/domain/bills.py`, `tests/domain/test_money.py`, `tests/domain/test_bills.py`

**Interfaces (produces):**

```python
@dataclass(frozen=True, slots=True)
class Money:
    minor: int
    currency: str                      # three uppercase letters
    @classmethod
    def parse(cls, text: str, currency: str, *, decimal: Literal[",", "."]) -> "Money"

class BillStatus(StrEnum): PAID; OVERDUE; PARTIAL; UNPAID; UNKNOWN

@dataclass(frozen=True, slots=True)
class BillFacts:
    provider_bill_id: str
    number: str | None
    issue_date: date | None
    due_date: date | None
    total: Money | None
    remaining: Money | None
    explicitly_paid: bool = False
    provider_status: str | None = None

@dataclass(frozen=True, slots=True)
class Amounts:                         # currency -> minor units
    outstanding: dict[str, int]; this_month: dict[str, int]; upcoming: dict[str, int]
    unknown_bills: int; mismatch: bool; incomplete: bool
    @property
    def due_now(self) -> dict[str, int]          # outstanding + this_month
    def __add__(self, other: "Amounts") -> "Amounts"

@dataclass(frozen=True, slots=True)
class LocationFacts:
    provider_location_id: str; label: str; bills: tuple[BillFacts, ...]; balance: Money | None = None

def today_in_bucharest(now: datetime) -> date
def derive_status(bill: BillFacts, today: date, *, manually_paid: bool = False) -> BillStatus
def location_amounts(bills: Sequence[tuple[BillFacts, bool]], balance: Money | None, today: date) -> Amounts
```

The `bool` in `location_amounts` is the manual-paid flag.

- [ ] **Step 1:** Write failing money tests: `"1.234,56"` with `decimal=","` gives 123456; `"1234.56"` with `"."` gives 123456; `"89"` gives 8900; `"-5,00"` gives -500; empty text, `"1,234"` with `decimal=","`, and `"abc"` raise `ValueError`.
- [ ] **Step 2:** Write failing status and totals tests. `bill(remaining, due, total=10000, **kw)` is a helper building RON facts; `T = date(2026, 12, 23)`.

```python
@pytest.mark.parametrize("facts,expected", [
    (bill(0, date(2026,12,1)), PAID),
    (bill(None, None, explicitly_paid=True), PAID),
    (bill(-500, date(2026,12,1)), PAID),            # credit
    (bill(10000, date(2026,12,22)), OVERDUE),
    (bill(10000, T), UNPAID),                       # due today
    (bill(4000, date(2026,12,30)), PARTIAL),
    (bill(4000, date(2026,12,22)), OVERDUE),
    (bill(10000, None), UNPAID),
    (bill(None, date(2026,12,1)), UNKNOWN),
])
def test_status(facts, expected): assert derive_status(facts, T) is expected

def test_today_uses_bucharest():
    assert today_in_bucharest(datetime(2026,12,22,22,30,tzinfo=UTC)) == T

def test_groups_do_not_overlap():
    a = location_amounts([(bill(8900, date(2026,12,15)), False), (bill(41230, date(2026,12,30)), False),
                          (bill(7000, date(2027,1,10)), False)], None, T)
    assert (a.outstanding, a.this_month, a.upcoming) == ({"RON": 8900}, {"RON": 41230}, {"RON": 7000})
    assert a.due_now == {"RON": 50130}

def test_no_due_date_is_outstanding():
    assert location_amounts([(bill(100, None), False)], None, T).outstanding == {"RON": 100}

def test_unknown_uses_balance_instead_of_bills():
    a = location_amounts([(bill(None, None), False), (bill(100, T), False)], Money(900, "RON"), T)
    assert a.due_now == {"RON": 900} and a.unknown_bills == 1 and not a.incomplete

def test_unknown_without_balance_is_incomplete():
    assert location_amounts([(bill(None, None), False)], None, T).incomplete

def test_known_bills_win_over_different_balance():
    a = location_amounts([(bill(100, T), False)], Money(900, "RON"), T)
    assert a.due_now == {"RON": 100} and a.mismatch

def test_negative_balance_counts_as_zero():
    assert location_amounts([], Money(-500, "RON"), T).due_now == {}

def test_manual_paid_is_excluded():
    assert location_amounts([(bill(100, T), True)], None, T).due_now == {}
```

- [ ] **Step 3:** Add Hypothesis properties: `due_now` is never negative; for known bills, the three groups sum to all positive remaining amounts; RON and EUR never mix.
- [ ] **Step 4:** Run `uv run pytest tests/domain`. Expected: FAIL. Implement. Expected: PASS.
- [ ] **Step 5:** Commit `feat: money, bill status and totals`.

### Task 3: Storage

**Files:** Create `src/bill_collector/storage/tables.py`, `src/bill_collector/storage/repo.py`, `src/bill_collector/storage/migrations/`, `alembic.ini`, `tests/storage/test_repo.py`

**Interfaces:**
- Consumes: `BillFacts`, `LocationFacts`, `Money`.
- Produces: tables `household`, `account`, `secret`, `location`, `bill`, `check_run`, `admin`, `web_session`, `meta`; and:

```python
class AccountState(StrEnum): NEW; OK; FAILING; ACTION_REQUIRED; INVALID_CREDENTIALS
class RunOutcome(StrEnum): RUNNING; OK; PARTIAL; FAILED; INTERRUPTED

SecretKind = Literal["credentials", "session"]

class Repo:
    def __init__(self, engine: Engine) -> None
    def add_household(self, name: str) -> Household                       # .id .name .slug
    def add_account(self, household_id: str, connector: str, label: str, settings: dict[str, str]) -> Account
    def delete_account(self, account_id: str) -> None                     # also secrets, locations, bills, runs
    def assign_location(self, location_id: str, household_id: str | None) -> None   # None = inherit
    def save_locations(self, account_id: str, items: Sequence[LocationFacts], now: datetime) -> None
    def set_manual_paid(self, bill_id: str, paid: bool, now: datetime) -> None
    def set_state(self, account_id: str, state: AccountState) -> None
    def start_run(self, account_id: str, now: datetime) -> str
    def finish_run(self, run_id: str, outcome: RunOutcome, category: str | None, bills: int, now: datetime) -> None
    def interrupt_open_runs(self, now: datetime) -> int
    def put_secret(self, account_id: str, kind: SecretKind, sealed: bytes) -> None
    def get_secret(self, account_id: str, kind: SecretKind) -> bytes | None

def open_database(data_dir: Path) -> Engine      # migrates; WAL; foreign keys on
```

IDs are random 128-bit URL-safe strings. `account` also has `short_id` (8 random characters) for future metric labels. Read queries for later tasks (`list_households`, `list_accounts`, `list_locations`, `list_bills`, `list_runs`) return frozen dataclasses with the column names.

- [ ] **Step 1:** Write failing tests:
  - `test_saving_twice_updates_instead_of_duplicating`: same bill ID with a new remaining amount leaves 1 row, `first_seen` unchanged, `last_seen` updated.
  - `test_missing_bill_keeps_last_state`: bill absent from the second save is still present with its old remaining amount.
  - `test_same_bill_id_in_two_locations_is_two_bills`.
  - `test_manual_paid_survives_same_amount_but_not_changed_amount`.
  - `test_reassigned_location_keeps_household_after_save`.
  - `test_slugs`: `Părinți` gives `parinti`; adding it again gives `parinti-2`; `!!!` gives `household`.
  - `test_delete_account_removes_everything`: no rows left in the dependent tables.
  - `test_upgrade_from_empty_and_schema_matches_models`: Alembic autogenerate reports no differences.
- [ ] **Step 2:** Run `uv run pytest tests/storage`. Expected: FAIL. Implement with one Alembic revision. `save_locations` is a single transaction. Expected: PASS.
- [ ] **Step 3:** Commit `feat: storage and migrations`.

### Task 4: Credential vault

**Files:** Create `src/bill_collector/vault.py`, `tests/test_vault.py`

**Interfaces:**
- Consumes: `Repo.put_secret`, `Repo.get_secret`, `Settings.key_file`.
- Produces:

```python
class VaultError(Exception): ...
class Vault:
    def __init__(self, repo: Repo, key: bytes) -> None      # raises VaultError if key does not match the database
    def store(self, account_id: str, kind: SecretKind, value: dict[str, Any]) -> None
    def load(self, account_id: str, kind: SecretKind) -> dict[str, Any] | None
    def rotate(self, new_key: bytes) -> None                # one transaction
def load_or_create_key(settings: Settings, *, has_secrets: bool) -> bytes
```

Format: byte `0x01`, 12-byte random nonce, AES-256-GCM ciphertext. Associated data: `account_id + ":" + kind`. A sealed marker in `meta` detects a wrong key. Key files hold 32 bytes as URL-safe base64. Without `key_file`, the key is in the OS keychain under service `bill-collector`.

- [ ] **Step 1:** Write failing tests:
  - Round trip works; two stores of the same value give different bytes; plaintext appears nowhere in the database file.
  - Moving a sealed record to another account or kind raises `VaultError`; so does changing any byte.
  - A wrong key raises on construction. A missing key with `has_secrets=True` raises and creates nothing.
  - After `rotate`, the new key reads every secret and the old key raises. A failure halfway leaves the old key working.
  - On Linux, a key file readable by group or others is refused unless it is under `/run/secrets`.
  - `repr()` of `Vault` and `VaultError` messages contain no key or secret.
- [ ] **Step 2:** Run `uv run pytest tests/test_vault.py`. Expected: FAIL. Implement; tests use a fake keyring backend. For keychain rotation, store the new key as `pending`, rotate, then promote; at startup, try `pending` if the main key fails. Expected: PASS.
- [ ] **Step 3:** Commit `feat: encrypted credential vault`.

### Task 5: Connector contract and simulated provider

**Files:** Create `src/bill_collector/logs.py`, `src/bill_collector/connectors/{base,http,registry,simulated}.py`, `tests/connectors/{contract.py,test_http.py,test_simulated.py}`, `tests/test_logs.py`

**Interfaces:**
- Consumes: `LocationFacts` from `domain/bills.py`. Connectors never import from `storage`; a test asserts this.
- Produces:

```python
@dataclass(frozen=True, slots=True)
class Field: name: str; label_key: str; secret: bool; required: bool = True; pattern: str | None = None
@dataclass(frozen=True, slots=True)
class Manifest:
    id: str; name: str; hosts: frozenset[str]; fields: tuple[Field, ...]
    interactive_login: bool = False; keep_alive: timedelta | None = None
@dataclass(frozen=True, slots=True)
class Challenge:
    kind: Literal["choice", "code", "paste"]; prompt_key: str
    options: tuple[tuple[str, str], ...] = (); state: dict[str, Any] = field(default_factory=dict, repr=False)
@dataclass(frozen=True, slots=True)
class Snapshot: locations: tuple[LocationFacts, ...]; complete: bool

Session = dict[str, Any]
class ErrorCategory(StrEnum):
    INVALID_CREDENTIALS; ACTION_REQUIRED; RATE_LIMITED; BLOCKED; PROVIDER_UNAVAILABLE; FORMAT_CHANGED
class ConnectorError(Exception):
    def __init__(self, category: ErrorCategory, detail_key: str) -> None
class SessionExpired(Exception): ...        # internal signal, never stored as a category

@dataclass(slots=True)
class Context:
    http: httpx.AsyncClient; log: SafeLogger; now: Callable[[], datetime]
    save_session: Callable[[Session], None]

class Connector(Protocol):                  # login / answer / refresh / fetch exactly as spec 3.4
def restricted_client(hosts: frozenset[str]) -> httpx.AsyncClient
class Registry:
    def __init__(self, *, enable_simulated: bool) -> None
    def get(self, connector_id: str) -> Connector      # KeyError if unknown
    def all(self) -> tuple[Connector, ...]
```

`Credentials` is `dict[str, str]`; `Reply` is `str`. `SafeLogger.info(event: str, **fields)` accepts only `account`, `connector`, `category`, `outcome`, `duration_ms`, `bills`, `status`, `attempt`; other field names raise in tests and are dropped in production.

- [ ] **Step 1:** Write failing HTTP tests with `httpx.MockTransport`: a host outside the list, a lookalike such as `ppcenergy.ro.evil.test`, plain `http://`, and a redirect to a foreign host are each refused before any request leaves. Responses over 5 MiB raise `FORMAT_CHANGED`. Timeout is 30 seconds. TLS verification cannot be disabled by a connector.
- [ ] **Step 2:** Write failing logging tests: exceptions carrying a request with an `Authorization` header produce output without the header, URL query or body; httpx's own loggers are set to WARNING.
- [ ] **Step 3:** Write the shared contract suite `ConnectorContract` in `contract.py`. Subclasses provide a connector and simulated responses. It checks: valid login then fetch; wrong password gives `INVALID_CREDENTIALS`; expired session raises `SessionExpired`; an unexpected page gives `FORMAT_CHANGED` and not an empty snapshot; HTTP 429 gives `RATE_LIMITED`; HTTP 5xx gives `PROVIDER_UNAVAILABLE`; rotated tokens reach `save_session` before the next request.
- [ ] **Step 4:** Run `uv run pytest tests/connectors tests/test_logs.py`. Expected: FAIL. Implement. The simulated connector runs in memory; its `scenario` field selects `normal`, `multi_address`, `sms`, `wrong_password`, `expired`, `down`, `malformed` or `partial`. It is registered only when `enable_simulated` is true. Expected: PASS.
- [ ] **Step 5:** Commit `feat: connector contract and simulated provider`.

### Task 6: PPC and Engie discovery (needs the owner)

Runs as soon as Task 5 is done; later tasks do not wait for it. These are throwaway scripts, not connectors.

**Files:** Create `tools/discovery/{shape,ppc,engie}.py`, `tests/tools/test_shape.py`, `docs/discovery/README.md`

**Interfaces:** `shape(value: Any, *, keep: frozenset[str] = frozenset()) -> Any` replaces every leaf with its type and format (`"str:date(dd.mm.yyyy)"`, `"str:decimal(,)"`, `"int"`) and keeps values only for keys in `keep`, which is limited to status-like fields.

- [ ] **Step 1:** Write failing tests: names, addresses, amounts, IDs and tokens never appear in the output; keys and list lengths do; a kept value longer than 40 characters or containing three or more digits is replaced anyway; dictionary keys containing three or more digits become `"<id>"`.
- [ ] **Step 2:** Implement `shape`, then both scripts using `restricted_client`. They ask for credentials with `getpass`, never save them, make **one** login attempt, call only the read operations in spec 4.1 and 4.2, and write shapes to the git-ignored `discovery-output/`. Run `uv run pytest tests/tools`. Expected: PASS. Commit `feat: redacted discovery tools`.
- [ ] **Step 3 (owner):** Run `uv run python tools/discovery/ppc.py` and `uv run python tools/discovery/engie.py` in their own terminal, and review the output files.
- [ ] **Step 4:** With the owner's agreement, record in `docs/discovery/ppc.md` and `engie.md`: whether login worked; fields for total, remaining, due date and status; for PPC, whether paid bills are absent from the outstanding list; for Engie, whether gas and electricity share a balance. End each with **go**, **fallback** or **park**, following spec section 8.
- [ ] **Step 5:** Commit the two reports only.

### Task 7: Runner

**Files:** Create `src/bill_collector/runner.py`, `tests/test_runner.py`

**Interfaces:**
- Consumes: `Repo`, `Vault`, `Registry`, `Context`.
- Produces: `class Runner(repo, vault, registry, clock)` with `async check(account_id: str) -> RunOutcome`, `async keep_alive(account_id: str) -> None`, `lock(account_id: str) -> asyncio.Lock`, `recover() -> int`.

Flow: use the stored session; without one, log in. On `SessionExpired`, try `refresh` once, then `login` once, then fetch once more. If `interactive_login` is true, a background check **never** calls `login`. A `Challenge` during a background check means `ACTION_REQUIRED`.

- [ ] **Step 1:** Write failing tests:
  - A normal check stores bills, sets `OK` and records one run.
  - `down` keeps the old bills, sets `FAILING` and records the category.
  - `partial` stores what was returned with outcome `PARTIAL`, sets `FAILING`, and does not count as a full success.
  - `wrong_password` sets `INVALID_CREDENTIALS`; login was called exactly once.
  - An expired session on an interactive connector sets `ACTION_REQUIRED` with zero login calls.
  - A session saved during `refresh` survives an exception raised immediately afterwards.
  - An unexpected `RuntimeError` in a connector records `FORMAT_CHANGED`, releases the lock and does not escape.
  - Two simultaneous checks of one account run one after the other.
  - `recover()` closes a leftover `RUNNING` run as `INTERRUPTED`, and the account can be checked again.
- [ ] **Step 2:** Run `uv run pytest tests/test_runner.py`. Expected: FAIL. Implement. Expected: PASS. Commit `feat: account check runner`.

### Task 8: Scheduler

**Files:** Create `src/bill_collector/scheduler.py`, `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `Runner.check`, `Runner.keep_alive`, `Repo.list_runs`.
- Produces: `slot_for(account_id: str, day: date, start: time, end: time) -> datetime` (UTC, from a SHA-256 of the ID); `next_action(account, runs, now, *, window: tuple[time, time], keep_alive: timedelta | None, last_session_save: datetime | None) -> Literal["check", "keep_alive"] | None` (pure; add `updated_at` to `secret` to supply the last value); `can_check_now(runs, now) -> bool`; `class Scheduler` with `async run(stop: asyncio.Event)`, evaluating every 30 seconds.

Retries after a temporary failure: 5, 15 and 45 minutes after the previous attempt, then wait for the next daily slot.

- [ ] **Step 1:** Write failing tests with a fake clock:
  - The slot is stable, lies inside the window, and stays at the same local time across both clock changes.
  - One check per day; a slot missed while off runs at startup; two missed days cause one check.
  - `PROVIDER_UNAVAILABLE`, `FORMAT_CHANGED` and `PARTIAL` or `INTERRUPTED` runs retry on the schedule above, at most three times.
  - `RATE_LIMITED` and `BLOCKED` wait for the next slot.
  - `INVALID_CREDENTIALS` and `ACTION_REQUIRED` cause no checks and no keep-alives.
  - "Check now" is refused 14 minutes after the last attempt and allowed after 15.
  - A slow account does not delay others; at most 3 checks run at once.
  - Stopping waits up to 10 seconds, then cancels.
- [ ] **Step 2:** Run `uv run pytest tests/test_scheduler.py`. Expected: FAIL. Implement. Expected: PASS. Commit `feat: daily scheduler`.

### Task 9: Overview service

**Files:** Create `src/bill_collector/overview.py`, `tests/test_overview.py`

**Interfaces:**
- Consumes: `Repo` read queries, `location_amounts`, `derive_status`.
- Produces: `Completeness` (`COMPLETE`, `STALE`, `INCOMPLETE`); `build_overview(repo, now, household_slug: str | None = None) -> Overview`, with `total: Amounts`, `completeness`, and `households`, each containing its own amounts, completeness, bills and accounts (state, last success, next step); `month_view(repo, year: int, month: int, household_slug: str | None) -> list[BillRow]`.

`INCOMPLETE` outranks `STALE`. Stale means no `OK` run in the last 48 hours.

- [ ] **Step 1:** Write failing tests:
  - Household totals sum to the overall total.
  - One account whose two locations belong to different households contributes to each separately.
  - An account failing for 49 hours keeps its amounts and makes its household `STALE`, leaving the other `COMPLETE`.
  - An account that never succeeded makes its household `INCOMPLETE`.
  - No accounts gives an empty overview, not a zero marked complete.
  - The month view includes paid bills and separates currencies.
- [ ] **Step 2:** Run `uv run pytest tests/test_overview.py`. Expected: FAIL. Implement. Expected: PASS. Commit `feat: household overview`.

### Task 10: Web application and administrator sign-in

**Files:** Create `src/bill_collector/web/{app,auth}.py`, base and sign-in templates, `web/i18n/{en,ro}.json`, `tests/web/test_auth.py`, `tests/web/test_headers.py`, `tests/web/test_i18n.py`

**Interfaces:**
- Produces: `create_app(settings: Settings, services: Services) -> FastAPI`, where `Services` holds `repo`, `vault`, `registry`, `runner`, `clock`; dependency `require_admin`; `require_csrf`; template function `t(key, **values)`; `GET /healthz` returning only `{"status": "ok"}`.

Settled values: Argon2id library defaults; password at least 12 characters; session cookie `HttpOnly`, `SameSite=Strict`, 12 hours idle and 7 days at most; `Secure` when `public_url` is HTTPS; session tokens stored as SHA-256. After 5 failed sign-ins, wait 30 seconds, doubling up to 15 minutes, applied globally because there is one administrator.

- [ ] **Step 1:** Write failing tests:
  - Without an administrator, every page leads to setup; setup needs the console token; the token works once.
  - Every route except `/healthz`, sign-in, setup and static files refuses anonymous requests. The test walks `app.routes`, so new routes are covered automatically.
  - A state-changing request without a valid CSRF token gets 403. The session ID changes at sign-in and stops working after sign-out.
  - The sixth quick attempt is refused, even with the right password.
  - An unknown `Host` header gets 400. `X-Forwarded-*` is ignored unless the peer is in `trusted_proxies`.
  - The content security policy is `default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'`, with `nosniff`, `no-referrer`, and `no-store` on pages with data.
  - English and Romanian files have identical keys and placeholders.
  - A server error shows a generic page with no exception text.
- [ ] **Step 2:** Run `uv run pytest tests/web`. Expected: FAIL. Implement. FastAPI's own docs pages are off. Expected: PASS. Commit `feat: web application and administrator sign-in`.

### Task 11: Dashboard and guided provider sign-in

**Files:** Create `src/bill_collector/web/{pages,signin}.py`, templates `overview`, `bills`, `accounts`, `account_signin`, `health`, `settings`, `web/static/{app.css,htmx.min.js}`, `tests/web/test_pages.py`, `tests/web/test_signin.py`

**Interfaces:**
- Consumes: `build_overview`, `month_view`, `can_check_now`, `Runner`, `Connector.login`, `Connector.answer`.
- Produces: `/`, `/bills`, `/accounts`, `/accounts/{id}/signin`, `/health`, `/settings`; POST actions for adding and deleting households and accounts, assigning locations, checking now, and setting or clearing a manual payment.

A pending challenge lives in memory for 10 minutes, tied to the web session and account. Restarting means starting again.

- [ ] **Step 1:** Write failing page tests:
  - The overview shows the four groups, a "data incomplete" or "old data" label where due, and the household filter.
  - An unknown amount shows as "unknown", never `0,00`.
  - Amounts and dates follow the language: `1.234,56 RON` in Romanian, `1,234.56 RON` in English.
  - A location named `<script>alert(1)</script>` is displayed as text.
  - Deleting an account requires typing its label.
  - Pages work without JavaScript.
- [ ] **Step 2:** Write failing sign-in tests: the `sms` scenario passes through choice and code to a stored session; a wrong code can be tried again at most 3 times; another web session cannot answer the challenge; an expired challenge restarts cleanly; stored secrets never appear in any response, including after a validation error; success resumes a paused account and starts a check.
- [ ] **Step 3:** Run `uv run pytest tests/web`. Expected: FAIL. Implement. HTMX is vendored with its licence and checksum, with injected styles and `eval` disabled so the policy above holds. Expected: PASS.
- [ ] **Step 4:** Start the app with the simulated provider, walk through setup, two households, SMS sign-in and a failing account in a browser at desktop and phone widths, and fix what looks wrong. Commit `feat: dashboard and guided sign-in`.

### Task 12: Command line and Docker image

**Files:** Create `src/bill_collector/cli.py`, `Dockerfile`, `.dockerignore`, `compose.yaml`, `tests/test_cli.py`, `tests/image/test_image.py`

**Interfaces:** `bill-collector serve`, `create-key --out PATH`, `rotate-key [--new-key-file PATH]`, `reset-admin`, `reset-credentials` (recovery from a lost key: after typed confirmation, deletes all sealed secrets and the marker, sets every account to `ACTION_REQUIRED`, creates a new key; bills are kept), `backup --out PATH`. `serve` takes an exclusive `filelock` on the data folder, runs migrations, calls `Runner.recover()`, then starts the web server and scheduler together.

- [ ] **Step 1:** Write failing tests: a second `serve` or a `rotate-key` during `serve` exits with code 2 and a clear message; `backup` uses SQLite's backup API, contains no key and refuses to overwrite; `create-key` refuses to overwrite and sets mode 0600 on Linux; `reset-admin` ends all sessions; a non-local `host` with an HTTP `public_url` prints a warning.
- [ ] **Step 2:** Run `uv run pytest tests/test_cli.py`. Expected: FAIL. Implement. Expected: PASS.
- [ ] **Step 3:** Write the image: multi-stage, `python:3.13-slim` pinned by digest, non-root UID 10001, `/data` volume, key from `/run/secrets/bill_collector_key`, health check on `/healthz`. Compose adds `read_only`, `cap_drop: [ALL]`, `no-new-privileges`, a `/tmp` tmpfs and port `127.0.0.1:8080:8080`.
- [ ] **Step 4:** `tests/image` (nox session `image`) checks: the container becomes healthy with the Compose restrictions; it is not running as root; it exits with a clear message when the key is missing; `docker history` and the files contain no secrets. Run `uv run nox -s image`. Expected: PASS.
- [ ] **Step 5:** Install the built wheel into an empty environment and run `bill-collector --help`. Commit `feat: command line and Docker image`.

### Task 13: CI pipeline and documentation

**Files:** Create `.github/workflows/{ci,nightly,release}.yml`, `.github/{dependabot.yml,pull_request_template.md,ISSUE_TEMPLATE/}`, `.gitleaks.toml`, `mkdocs.yml`, `docs/{index,install,docker,security,backup,connectors}.md`, `SECURITY.md`, `CONTRIBUTING.md`, `THIRD_PARTY_NOTICES.md`, `security-exceptions.yml`, `tools/check_exceptions.py`, `tests/tools/test_exceptions.py`

- [ ] **Step 1:** Write `ci.yml` as independent parallel jobs: nox sessions on Windows and Linux; Gitleaks over full history; Semgrep; CodeQL (skipped while the repository is private); dependency review; Hadolint; image build for amd64 and arm64 with Grype and a Syft SBOM; docs with link check. Default permissions are `contents: read`; actions are pinned to full commit hashes looked up with `gh api`; `pull_request_target` is not used.
- [ ] **Step 2:** Write failing tests for `check_exceptions.py`: an entry without `owner`, `reason` or `expires`, or already expired, exits with 1. Implement, and add to CI. pip-audit and Grype ignore lists are generated from this file.
- [ ] **Step 3:** `nightly.yml` repeats the dependency and image scans. `release.yml` runs on version tags, refuses to proceed while an open issue has `release-blocker`, and attaches a signed image, wheel and SBOM. It is not triggered in M1.
- [ ] **Step 4:** Write the docs, including the limits stated in spec 3.6 and the unofficial-project notice in spec 9. The pull request template carries the documentation, fixture-redaction and threat-model checks.
- [ ] **Step 5:** Run `actionlint`, Gitleaks, Semgrep, Hadolint and Grype locally through their containers. Prove the gate works by planting, one at a time on a scratch branch, a fake secret, a function over complexity 10 and a broken docs link; each must fail. Delete the scratch branch. Commit `ci: quality and security pipeline`.
- **Deferred by the owner (2026-12-23):** no GitHub repository is created and nothing is pushed in M1. Report the workflows as untested on GitHub.

### Task 14: M1 security review

**Files:** Create `docs/threat-model.md`, `docs/security/2026-m1-review.md`, `tools/dast/`, nox session `dast`

- [ ] **Step 1:** Write the threat model: assets, entry points, trust boundaries, and the attacker positions "same network", "malicious website open in the owner's browser", "compromised provider response", "stolen backup" and "malicious pull request".
- [ ] **Step 2:** `nox -s dast` starts the image with the simulated provider and throwaway data, then runs an authenticated OWASP ZAP scan and Schemathesis. The OpenAPI file is generated from the app object and not served. ZAP and the target share an internal Docker network without internet access.
- [ ] **Step 3:** Test by hand: sign-in throttling, session theft and fixation, CSRF, DNS rebinding, stored script injection through every provider text field, request forgery through connector settings, oversized and malicious provider responses, secret search across logs, errors, database and backup, and the container's restrictions.
- [ ] **Step 4:** Write the report with scope, method, findings with severity and evidence, and what was **not** tested. Turn each fixed finding into a regression test. No critical or high finding may remain open; medium ones need a fix or a dated exception.
- [ ] **Step 5:** Run the full gate again, then commit `docs: M1 security review`.

## Done when

- `uv run nox`, `nox -s image` and `nox -s dast` pass.
- A new user can install the app either way, add two households, and complete a simulated SMS sign-in.
- PPC and Engie each have a go, fallback or park decision.
- The security report has no open critical or high finding.

Next: the M2 plan, written from the discovery reports.
