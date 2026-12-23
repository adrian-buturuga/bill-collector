"""Learn how Engie Romania's answers look, without keeping any data from them.

The request format is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from urllib.parse import quote

from common import MAX_LOCATIONS, TIME_ZONE, Outcome, Provider, Recorder, StoppedError
from common import UnreadableError, amount, dicts, run, text_of
from shape import STATUS_FIELDS, safe_key, shape

BASE = "https://gwss.engie.ro/myservices/v1"
REFRESH_URL = "https://auth.engie.ro/oauth/token"
LOGIN = "login"
REFRESH = "token refresh"
READ_AGAIN = "read with the new token"
PLACES = "places of consumption"
DIVISIONS = "divisions"
CONTRACTS = "contracts"
WIDGET = "balance widget"
BALANCE = "balance details"
BALANCE_FORM = "balance details as a form"
HISTORY_ONLY = "invoice history-only"
HISTORY = "invoice history"
_PLACES_PATH = "placesofconsumption"

_CLIENT_ID = "hMpDTLmC0C8szydob7zqUs231mQoDuyK"  # the app's own public identifier
_DEVICE = {
    "Accept": "application/json",
    "source": "android",
    "App-Version": "2.1.11",
    "App-Build": "177",
    "OS-Version": "14",
    "OS-Platform": "android",
    "Device-Type": "phone",
    "Device-Manufacturer": "Samsung",
    "Device-Model": "SM-S926B",
    "Screen-Height": "2340",
    "Screen-Width": "1080",
    "Device-Id": "discovery-script",
    "User-Agent": "DiscoveryScript/1.0 MyENGIE/2.1.11",
}

type Row = dict[str, Any]


class Shared(StrEnum):
    """Whether gas and electricity have the same contract account."""

    YES = "yes"
    NO = "no"
    ONE_SERVICE = "cannot be answered: only one service"
    UNCLEAR = "not clear from the answers"


@dataclass(slots=True)
class Remaining:
    """How many bills have which kind of remaining amount."""

    remaining_zero: int = 0
    remaining_positive: int = 0
    remaining_negative: int = 0
    missing: int = 0


@dataclass(frozen=True, slots=True)
class Balance:
    """What one of the balance answers says."""

    sign: str | None
    equals_unpaid_bills: bool | None
    rows: int
    rows_with_gas_and_electricity: int


@dataclass(frozen=True, slots=True)
class Facts:
    """Counts and yes/no answers; ``None`` means it could not be determined."""

    complete: bool
    token_refresh_worked: bool | None
    refresh_returned_new_refresh_token: bool | None
    read_with_new_token_worked: bool | None
    locations: int
    locations_checked: int
    divisions: int
    divisions_per_location: list[int | None]
    contract_accounts_found: int
    contract_accounts_per_location: list[int]
    gas_and_electricity_share_contract_account: Shared
    bills: int
    bills_per_location: list[int | None]
    bills_listed_more_than_once: int
    status_like_fields: list[str]
    remaining_like_fields: list[str]
    due_date_like_fields: list[str]
    total_like_fields: list[str]
    status_values: dict[str, list[str]]
    paid_looking_bills: Remaining
    unpaid_looking_bills: Remaining
    unrecognised_bills: Remaining
    widget_balance: Balance | None
    details_balance: Balance | None
    balance_totals_agree: bool | None


def read_json(body: bytes) -> tuple[Any, bool]:
    """The data of a JSON answer, and whether it says it is an error."""
    if not body.strip():
        return None, False
    try:
        data = json.loads(body, parse_float=Decimal)
    except (ValueError, RecursionError):
        raise UnreadableError from None
    return data, isinstance(data, dict) and data.get("error") is True


# --- Finding things in answers whose field names are not known for certain ---


def _plain(key: str) -> str:
    return key.replace("_", "").casefold()


def _first(row: Row, *names: str) -> str:
    """The first non-empty value under one of the names, written with or without underscores."""
    by_name = {_plain(key): text_of(value) for key, value in row.items()}
    return next(filter(None, (by_name.get(name, "") for name in names)), "")


_ACCOUNT = (
    "contractaccount",
    "contractaccountnumber",
    "contractaccountcode",
    "ca",
    "canumber",
    "contractnumber",
    "accountnumber",
)
_POC = ("pocnumber", "poc", "codlocconsum", "id", "number")
_PARTNER = ("pa", "partner", "partnerid", "partneraccount", "clientid", "customerid")
_DIVISION = ("division", "utility", "service", "type")
_BILL_ID = (
    "invoicenumber",
    "numarfactura",
    "nrfactura",
    "documentnumber",
    "invoiceno",
    "invoiceid",
    "id",
    "number",
    "nr",
)
# A row with one of these is a bill. A lone status is not enough: envelopes have one too.
_BILL_MARKS = frozenset(_BILL_ID[:6]) | {
    "issuedate",
    "invoicedate",
    "dataemitere",
    "dataemiterii",
    "duedate",
    "scadenta",
    "datascadenta",
    "restdeplata",
    "valoarefactura",
    "invoiceamount",
    "amounttopay",
}
_GAS = frozenset({"gaz", "gas", "gaze", "gaze naturale"})
_ELECTRICITY = frozenset(
    {
        "elec",
        "electricitate",
        "electricity",
        "energie electrica",
        "energie electrică",
        "curent",
        "ee",
    }
)


def _outermost(answer: Any, test: Callable[[Row], bool]) -> list[Row]:
    """The rows that pass the test, without looking inside those."""
    if isinstance(answer, list):
        return [row for item in answer for row in _outermost(item, test)]
    if not isinstance(answer, dict):
        return []
    if test(answer):
        return [answer]
    return [row for value in answer.values() for row in _outermost(value, test)]


def _places(answer: Any) -> list[Row]:
    for row in dicts(answer):
        for key, value in row.items():
            if _plain(key) in ("placesofconsumption", "pocs") and isinstance(value, list):
                return [place for place in value if isinstance(place, dict)]
    return _outermost(answer, lambda row: bool(_first(row, *_POC)))


def _partner(place: Row) -> str:
    return next(filter(None, (_first(row, *_PARTNER) for row in dicts(place))), "")


def _divisions(answer: Any) -> list[Row]:
    return _outermost(answer, lambda row: bool(_first(row, *_DIVISION[:2])))


def _bills(answer: Any) -> list[Row]:
    return _outermost(answer, lambda row: any(_plain(key) in _BILL_MARKS for key in row))


def _service(row: Row) -> str:
    name = _first(row, *_DIVISION).casefold()
    if name in _GAS:
        return "gas"
    return "electricity" if name in _ELECTRICITY else ""


def _accounts_by_service(value: Any, account: str = "") -> set[tuple[str, str]]:
    """Which contract account each service uses; a row without one belongs to its parent's."""
    if isinstance(value, list):
        return {pair for item in value for pair in _accounts_by_service(item, account)}
    if not isinstance(value, dict):
        return set()
    account = _first(value, *_ACCOUNT) or account
    service = _service(value)
    found = {(service, account)} if service and account else set()
    for inner in value.values():
        found |= _accounts_by_service(inner, account)
    return found


def _accounts(value: Any) -> list[str]:
    return sorted({_first(row, *_ACCOUNT) for row in dicts(value)} - {""})


def _shared_account(locations: list[list[Any]]) -> Shared:
    """Compare the accounts of the services; each item holds what is known of a location."""
    pairs: set[tuple[str, str]] = set()
    services: set[str] = set()
    unclear = False
    for known in locations:
        # A failed answer or a name that is not recognised may hide the other service.
        named_services = [_service(row) for row in _divisions(known)]
        unclear = unclear or None in known or "" in named_services
        named = _accounts_by_service(known)
        accounts = _accounts(known)
        for service in {_service(row) for row in dicts(known)} - {""}:
            services.add(service)
            own = {pair for pair in named if pair[0] == service}
            if not own and len(accounts) == 1:
                own = {(service, accounts[0])}
            unclear = unclear or not own
            pairs |= own
    if len(services) < 2:
        return Shared.ONE_SERVICE if services and not unclear else Shared.UNCLEAR
    gas = {account for service, account in pairs if service == "gas"}
    if any(service == "electricity" and account in gas for service, account in pairs):
        return Shared.YES
    return Shared.UNCLEAR if unclear else Shared.NO


# --- Which fields mean what ---


def _is_status(key: str, value: Any) -> bool:
    name = _plain(key)
    if value is None or isinstance(value, dict | list):
        return False
    if any(word in name for word in ("status", "stare", "state")):
        return True
    named = any(word in name for word in ("paid", "achitat", "platit"))
    return named and (isinstance(value, bool) or amount(value) is None)


def _is_remaining(key: str, value: Any) -> bool:
    words = ("remaining", "unpaid", "sold", "balance", "ballance", "debt", "due", "neachitat")
    name = _plain(key)
    if any(word in name for word in ("date", "data", "day", "zile")):
        return False
    named = name.startswith("rest") or any(w in name for w in (*words, "deplata", "topay"))
    return named and amount(value) is not None


def _is_due_date(key: str, value: Any) -> bool:
    words = ("due", "scaden", "termen", "payuntil")
    kind = str(shape(value))
    return any(word in _plain(key) for word in words) and kind.startswith("str:date")


def _is_total(key: str, value: Any) -> bool:
    words = ("total", "amount", "value", "valoare", "suma")
    named = any(word in _plain(key) for word in words)
    return named and amount(value) is not None and not _is_remaining(key, value)


def _fields(
    bills: list[Row], private: frozenset[str], test: Callable[[str, Any], bool]
) -> list[str]:
    return sorted(
        {
            safe_key(key, private)
            for bill in bills
            for row in dicts(bill)
            for key, value in row.items()
            if test(key, value)
        }
    )


def _status_values(bills: list[Row], private: frozenset[str]) -> dict[str, list[str]]:
    found: dict[str, set[str]] = {}
    for bill in bills:
        for row in dicts(bill):
            for key, value in row.items():
                if _is_status(key, value):
                    name = safe_key(key, private)
                    shown = shape({name: value}, keep=STATUS_FIELDS, codes=True)[name]
                    found.setdefault(name, set()).add(str(shown))
    return {name: sorted(values) for name, values in sorted(found.items())}


def _remaining(bill: Row) -> Decimal | None:
    amounts = [amount(value) for key, value in bill.items() if _is_remaining(key, value)]
    return amounts[0] if amounts else None


_OPEN_WORDS = ("neachit", "neplat", "neplăt", "restan", "unpaid", "not_paid", "not paid", "partial")


def _says_unpaid(bill: Row) -> bool | None:
    """What the status says; ``None`` if there is none or it is not recognised."""
    for key, value in bill.items():
        if not _is_status(key, value):
            continue
        text = str(value).casefold()
        if any(word in text for word in _OPEN_WORDS):
            return True
        if any(word in text for word in ("achit", "platit", "plătit", "paid")):
            return False
        if isinstance(value, bool) and _plain(key) in ("paid", "achitat", "achitata"):
            return not value
    return None


def _looks_unpaid(bill: Row) -> bool | None:
    """``None`` if neither the status nor a remaining amount says."""
    said, remaining = _says_unpaid(bill), _remaining(bill)
    return remaining > 0 if said is None and remaining is not None else said


def _count_remaining(bills: list[Row], unpaid: bool | None) -> Remaining:
    counts = Remaining()
    for bill in bills:
        if _says_unpaid(bill) is not unpaid:
            continue
        remaining = _remaining(bill)
        if remaining is None:
            counts.missing += 1
        elif remaining == 0:
            counts.remaining_zero += 1
        elif remaining > 0:
            counts.remaining_positive += 1
        else:
            counts.remaining_negative += 1
    return counts


def _open_amount(bill: Row) -> Decimal | None:
    remaining = _remaining(bill)
    if remaining is not None:
        return remaining
    totals = [amount(value) for key, value in bill.items() if _is_total(key, value)]
    return totals[0] if totals else None


def _balance_total(answer: Any) -> Decimal | None:
    data = answer.get("data", answer) if isinstance(answer, dict) else answer
    rows = data if isinstance(data, list) else [data]
    if isinstance(data, dict) and "total" not in data and isinstance(data.get("details"), list):
        rows = data["details"]
    totals = [amount(row.get("total")) if isinstance(row, dict) else None for row in rows]
    known = [total for total in totals if total is not None]
    return sum(known, Decimal(0)) if known and len(known) == len(totals) else None


def _unique(bills: list[Row]) -> list[Row]:
    """Gas and electricity, or two locations, may list the same bill."""
    found: dict[str, Row] = {}
    for position, bill in enumerate(bills):
        found.setdefault(_first(bill, *_BILL_ID) or f"unnamed {position}", bill)
    return list(found.values())


def _open_total(bills: list[Row]) -> Decimal | None:
    """What the unpaid bills add up to, if every bill is clear."""
    states = [_looks_unpaid(bill) for bill in bills]
    amounts = [_open_amount(bill) for bill, unpaid in zip(bills, states, strict=True) if unpaid]
    known = [found for found in amounts if found is not None]
    return None if None in states or len(known) < len(amounts) else sum(known, Decimal(0))


def _describe_balance(answer: Any, unpaid: Decimal | None) -> Balance | None:
    if answer is None:
        return None
    total = _balance_total(answer)
    sign = None
    if total is not None:
        sign = "zero" if total == 0 else "positive" if total > 0 else "negative"
    rows = [
        [amount(row.get("gaz")), amount(row.get("electricitate"))]
        for row in dicts(answer)
        if "gaz" in row or "electricitate" in row
    ]
    return Balance(
        sign=sign,
        equals_unpaid_bills=None if total is None or unpaid is None else total == unpaid,
        rows=len(rows),
        rows_with_gas_and_electricity=sum(None not in row and 0 not in row for row in rows),
    )


# --- Requests ---


@dataclass(slots=True)
class _Service:
    recorder: Recorder
    token: str = ""
    refresh_token: str = ""

    def headers(self) -> dict[str, str]:
        return _DEVICE | ({"Authorization": f"Bearer {self.token}"} if self.token else {})

    async def sign_in(self) -> None:
        answer = await self.recorder.call(
            LOGIN,
            "POST",
            f"{BASE}/login",
            reader=read_json,
            login=True,
            headers=self.headers(),
            data={"username": self.recorder.email, "password": self.recorder.password},
        )
        body = answer if isinstance(answer, dict) else {}
        if isinstance(body.get("data"), dict):
            body = body["data"]
        self.token = _first(body, "token", "accesstoken")
        self.refresh_token = _first(body, "refreshtoken")
        self.recorder.secrets |= {self.token, self.refresh_token} - {""}
        if not self.token:
            raise StoppedError(Outcome.LOGIN_REFUSED)

    async def refresh(self) -> tuple[bool | None, bool | None]:
        """Whether a refresh works, and whether it replaces the refresh token."""
        if not self.refresh_token:
            return None, None
        answer = await self.recorder.call(
            REFRESH,
            "POST",
            REFRESH_URL,
            reader=read_json,
            may_refuse=True,
            headers=_DEVICE,
            data={
                "client_id": _CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "audience": "https://myservices.engie.ro",
            },
        )
        row = answer if isinstance(answer, dict) else {}
        token = _first(row, "accesstoken", "token")
        if not token:
            return False, None
        new = _first(row, "refreshtoken")
        self.recorder.secrets |= {token, new} - {""}
        self.token = token
        return True, new not in ("", self.refresh_token)

    async def get(
        self,
        operation: str,
        path: str,
        params: dict[str, str] | None = None,
        *,
        may_refuse: bool = False,
    ) -> Any:
        return await self.recorder.call(
            operation,
            "GET",
            f"{BASE}/{path}",
            reader=read_json,
            may_refuse=may_refuse,
            headers=self.headers() | {"Content-Type": "application/json"},
            params=params or {},
        )

    async def post_accounts(self, operation: str, path: str, **body: Any) -> Any:
        """Ask for a balance. It is a POST only because it takes a list of accounts."""
        return await self.recorder.call(
            operation, "POST", f"{BASE}/{path}", reader=read_json, headers=self.headers(), **body
        )

    async def balances(self, accounts: list[str]) -> tuple[Any, Any]:
        """The answers of the widget and of the details."""
        form = [("contract_account[]", (None, account)) for account in accounts]
        widget = await self.post_accounts(WIDGET, "widgets/ballance", files=form)
        path = "invoices/ballance-details"
        details = await self.post_accounts(BALANCE, path, json={"contract_account": accounts})
        if self.recorder.calls[-1]["http_status"] in (400, 415, 422):
            details = await self.post_accounts(BALANCE_FORM, path, files=form)
        return widget, details

    async def history(self, poc: str, partner: str) -> Any:
        today = datetime.now(TIME_ZONE).date()
        params = {
            "startDate": (today - timedelta(days=365)).isoformat(),
            "endDate": today.isoformat(),
            "pa": partner,
        }
        for operation, name in ((HISTORY_ONLY, "history-only"), (HISTORY, "history")):
            answer = await self.get(operation, f"invoices/{name}/{poc}", params)
            if answer is not None:
                return answer
        return None


@dataclass(slots=True)
class _Found:
    places: list[Row] = field(default_factory=list)
    checked: list[Row] = field(default_factory=list)
    divisions: list[Any] = field(default_factory=list)
    histories: list[Any] = field(default_factory=list)
    widget: Any = None
    details: Any = None
    refreshed: bool | None = None
    replaced: bool | None = None
    new_token_works: bool | None = None

    @property
    def accounts(self) -> list[str]:
        return _accounts([self.places, self.divisions])


def _ids(place: Row) -> tuple[str, str]:
    return quote(_first(place, *_POC), safe=""), _partner(place)


async def _read(service: _Service, found: _Found) -> None:
    """The most useful answers come first, in case the service stops answering."""
    places = {_ids(place): place for place in _places(await service.get(PLACES, _PLACES_PATH))}
    found.places = list(places.values())
    found.checked = [place for ids, place in places.items() if all(ids)][:MAX_LOCATIONS]
    ids = [_ids(place) for place in found.checked]
    for poc, partner in ids:
        path = f"{_PLACES_PATH}/divisions/{poc}"
        found.divisions.append(await service.get(DIVISIONS, path, {"pa": partner}))
    for poc, partner in ids:
        found.histories.append(await service.history(poc, partner))
    if found.accounts:
        found.widget, found.details = await service.balances(found.accounts)
    await service.get(CONTRACTS, "contracts")
    # Last, because the login token may stop working once it has been replaced.
    found.refreshed, found.replaced = await service.refresh()
    if found.refreshed:
        answer = await service.get(READ_AGAIN, _PLACES_PATH, may_refuse=True)
        found.new_token_works = answer is not None


def _count(answer: Any, find: Callable[[Any], list[Row]]) -> int | None:
    return None if answer is None else len(find(answer))


def _facts(recorder: Recorder, found: _Found) -> Facts:
    listed = [bill for answer in found.histories for bill in _bills(answer)]
    bills = _unique(listed)
    everything = len(found.histories) == len(found.places) and None not in found.histories
    unpaid = _open_total(bills) if everything else None
    totals = _balance_total(found.widget), _balance_total(found.details)
    divisions = [_count(answer, _divisions) for answer in found.divisions]
    known = [list(pair) for pair in zip(found.checked, found.divisions, strict=False)]
    private = recorder.private
    return Facts(
        complete=recorder.complete,
        token_refresh_worked=found.refreshed,
        refresh_returned_new_refresh_token=found.replaced,
        read_with_new_token_worked=found.new_token_works,
        locations=len(found.places),
        locations_checked=len(found.checked),
        divisions=sum(count or 0 for count in divisions),
        divisions_per_location=divisions,
        contract_accounts_found=len(found.accounts),
        contract_accounts_per_location=[len(_accounts(location)) for location in known],
        gas_and_electricity_share_contract_account=_shared_account(known),
        bills=len(bills),
        bills_per_location=[_count(answer, _bills) for answer in found.histories],
        bills_listed_more_than_once=len(listed) - len(bills),
        status_like_fields=_fields(bills, private, _is_status),
        remaining_like_fields=_fields(bills, private, _is_remaining),
        due_date_like_fields=_fields(bills, private, _is_due_date),
        total_like_fields=_fields(bills, private, _is_total),
        status_values=_status_values(bills, private),
        paid_looking_bills=_count_remaining(bills, False),
        unpaid_looking_bills=_count_remaining(bills, True),
        unrecognised_bills=_count_remaining(bills, None),
        widget_balance=_describe_balance(found.widget, unpaid),
        details_balance=_describe_balance(found.details, unpaid),
        balance_totals_agree=None if None in totals else totals[0] == totals[1],
    )


async def collect(recorder: Recorder) -> Facts:
    """Sign in once, then read locations, a year of bills, balances and contracts."""
    service = _Service(recorder)
    await service.sign_in()
    found = _Found()
    try:
        await _read(service, found)
    except StoppedError as stopped:
        if not found.places:
            raise
        recorder.ended = stopped.outcome
    return _facts(recorder, found)


PROVIDER = Provider(
    id="engie",
    name="Engie Romania",
    hosts=frozenset({"gwss.engie.ro", "auth.engie.ro"}),
    operations=(
        LOGIN,
        REFRESH,
        READ_AGAIN,
        PLACES,
        DIVISIONS,
        CONTRACTS,
        WIDGET,
        BALANCE,
        BALANCE_FORM,
        HISTORY_ONLY,
        HISTORY,
    ),
    facts=(Facts, Balance, Remaining),
    collect=collect,
    words=(*Shared, "zero", "positive", "negative"),
    status_codes=True,
)

if __name__ == "__main__":
    sys.exit(run(PROVIDER))
