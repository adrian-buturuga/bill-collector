"""Learn how Engie Romania's answers look, without keeping any data from them.

The request format is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from common import MAX_LOCATIONS, TIME_ZONE, Outcome, Provider, Recorder, StoppedError
from common import UnreadableError, amount, dicts, run, text_of
from shape import STATUS_FIELDS, safe_key, shape

BASE = "https://gwss.engie.ro/myservices/v1"
REFRESH_URL = "https://auth.engie.ro/oauth/token"
LOGIN = "login"
REFRESH = "token refresh"
PLACES = "places of consumption"
DIVISIONS = "divisions"
CONTRACTS = "contracts"
BALANCE = "balance details"
HISTORY_ONLY = "invoice history-only"
HISTORY = "invoice history"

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


@dataclass(frozen=True, slots=True)
class Facts:
    """Counts and yes/no answers; ``None`` means it could not be determined."""

    complete: bool
    token_refresh_worked: bool | None
    refresh_returned_new_refresh_token: bool | None
    locations: int
    locations_checked: int
    divisions: int
    divisions_per_location: list[int | None]
    bills: int
    bills_per_location: list[int | None]
    bills_listed_more_than_once: int
    status_like_fields: list[str]
    remaining_like_fields: list[str]
    due_date_like_fields: list[str]
    total_like_fields: list[str]
    status_values: dict[str, list[str]]
    bills_that_look_unpaid: int
    bills_with_unclear_status: int
    balance_equals_unpaid_bills: bool | None
    gas_and_electricity_share_contract_account: bool | None
    balance_splits_gas_and_electricity: bool | None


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


_ACCOUNT = ("contractaccount", "contractaccountnumber", "contractaccountcode", "ca", "canumber")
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


def _shared_account(answers: list[Any]) -> bool | None:
    pairs = _accounts_by_service(answers)
    gas = {account for service, account in pairs if service == "gas"}
    electricity = {account for service, account in pairs if service == "electricity"}
    return bool(gas & electricity) if gas and electricity else None


# --- Which fields mean what ---


def _is_status(key: str, value: Any) -> bool:
    words = ("status", "stare", "state", "paid", "achitat", "platit")
    if isinstance(value, dict | list) or not any(word in _plain(key) for word in words):
        return False
    return isinstance(value, bool) or amount(value) is None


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


def _fields(bills: list[Row], test: Callable[[str, Any], bool]) -> list[str]:
    return sorted(
        {
            safe_key(key)
            for bill in bills
            for row in dicts(bill)
            for key, value in row.items()
            if test(key, value)
        }
    )


def _status_values(bills: list[Row]) -> dict[str, list[str]]:
    found: dict[str, set[str]] = {}
    for bill in bills:
        for row in dicts(bill):
            for key, value in row.items():
                if _is_status(key, value):
                    name = safe_key(key)
                    shown = shape({name: value}, keep=STATUS_FIELDS)[name]
                    found.setdefault(name, set()).add(str(shown))
    return {name: sorted(values) for name, values in sorted(found.items())}


def _remaining(bill: Row) -> Decimal | None:
    amounts = [amount(value) for key, value in bill.items() if _is_remaining(key, value)]
    return amounts[0] if amounts else None


_OPEN_WORDS = ("neachit", "neplat", "neplăt", "restan", "unpaid", "not_paid", "not paid", "partial")


def _looks_unpaid(bill: Row) -> bool | None:
    """``None`` if the bill does not say."""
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
    remaining = _remaining(bill)
    return None if remaining is None else remaining > 0


def _open_amount(bill: Row) -> Decimal | None:
    remaining = _remaining(bill)
    if remaining is not None:
        return remaining
    totals = [amount(value) for key, value in bill.items() if _is_total(key, value)]
    return totals[0] if totals else None


def _balance(answer: Any) -> Decimal | None:
    data = answer.get("data", answer) if isinstance(answer, dict) else answer
    rows = data if isinstance(data, list) else [data]
    if rows and all(isinstance(row, dict) for row in rows):
        totals = [amount(row.get("total")) for row in rows]
        known = [total for total in totals if total is not None]
        return sum(known, Decimal(0)) if len(known) == len(totals) else None
    return None


def _unique(bills: list[Row]) -> list[Row]:
    """Gas and electricity, or two locations, may list the same bill."""
    found: dict[str, Row] = {}
    for position, bill in enumerate(bills):
        found.setdefault(_first(bill, *_BILL_ID) or f"unnamed {position}", bill)
    return list(found.values())


def _balance_matches(bills: list[Row], balance: Decimal | None, everything: bool) -> bool | None:
    states = [_looks_unpaid(bill) for bill in bills]
    amounts = [_open_amount(bill) for bill, unpaid in zip(bills, states, strict=True) if unpaid]
    if balance is None or not everything or None in states or None in amounts:
        return None
    return balance == sum((a for a in amounts if a is not None), Decimal(0))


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
        rows = list(dicts(answer))[:2]  # the answer itself, or what it wraps
        self.token = next(filter(None, (_first(r, "token", "accesstoken") for r in rows)), "")
        self.refresh_token = next(filter(None, (_first(r, "refreshtoken") for r in rows)), "")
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
            refresh=True,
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

    async def get(self, operation: str, path: str, **params: str) -> Any:
        return await self.recorder.call(
            operation,
            "GET",
            f"{BASE}/{path}",
            reader=read_json,
            headers=self.headers() | {"Content-Type": "application/json"},
            params=params,
        )

    async def balance(self, accounts: list[str]) -> Any:
        """Reads the balance; the service expects the accounts as a form."""
        return await self.recorder.call(
            BALANCE,
            "POST",
            f"{BASE}/invoices/ballance-details",
            reader=read_json,
            headers=self.headers(),
            files=[("contract_account[]", (None, account)) for account in accounts],
        )

    async def history(self, poc: str, partner: str) -> Any:
        today = datetime.now(TIME_ZONE).date()
        params = {
            "startDate": (today - timedelta(days=365)).isoformat(),
            "endDate": today.isoformat(),
            "pa": partner,
        }
        for operation, name in ((HISTORY_ONLY, "history-only"), (HISTORY, "history")):
            answer = await self.get(operation, f"invoices/{name}/{poc}", **params)
            if answer is not None:
                return answer
        return None


def _count(answer: Any, find: Callable[[Any], list[Row]]) -> int | None:
    return None if answer is None else len(find(answer))


async def collect(recorder: Recorder) -> Facts:
    """Sign in once, then read locations, contracts, balance and a year of bills."""
    service = _Service(recorder)
    await service.sign_in()
    refreshed, replaced = await service.refresh()
    places = _places(await service.get(PLACES, "placesofconsumption"))
    found = list(dict.fromkeys((quote(_first(p, *_POC), safe=""), _partner(p)) for p in places))
    checked = [(poc, partner) for poc, partner in found if poc and partner][:MAX_LOCATIONS]
    divisions = [
        await service.get(DIVISIONS, f"placesofconsumption/divisions/{poc}", pa=partner)
        for poc, partner in checked
    ]
    sources = [places, divisions, await service.get(CONTRACTS, "contracts")]
    accounts = sorted({_first(row, *_ACCOUNT) for row in dicts(sources)} - {""})
    balance = await service.balance(accounts) if accounts else None
    histories = [await service.history(poc, partner) for poc, partner in checked]

    listed = [bill for answer in histories for bill in _bills(answer)]
    bills = _unique(listed)
    states = [_looks_unpaid(bill) for bill in bills]
    everything = len(checked) == len(found) and None not in histories
    split = [row for row in dicts(balance) if "gaz" in row and "electricitate" in row]
    counts = [_count(answer, _divisions) for answer in divisions]
    return Facts(
        complete=recorder.complete,
        token_refresh_worked=refreshed,
        refresh_returned_new_refresh_token=replaced,
        locations=len(found),
        locations_checked=len(checked),
        divisions=sum(count or 0 for count in counts),
        divisions_per_location=counts,
        bills=len(bills),
        bills_per_location=[_count(answer, _bills) for answer in histories],
        bills_listed_more_than_once=len(listed) - len(bills),
        status_like_fields=_fields(bills, _is_status),
        remaining_like_fields=_fields(bills, _is_remaining),
        due_date_like_fields=_fields(bills, _is_due_date),
        total_like_fields=_fields(bills, _is_total),
        status_values=_status_values(bills),
        bills_that_look_unpaid=states.count(True),
        bills_with_unclear_status=states.count(None),
        balance_equals_unpaid_bills=_balance_matches(bills, _balance(balance), everything),
        gas_and_electricity_share_contract_account=_shared_account([*sources, balance]),
        balance_splits_gas_and_electricity=None if balance is None else bool(split),
    )


PROVIDER = Provider(
    id="engie",
    name="Engie Romania",
    hosts=frozenset({"gwss.engie.ro", "auth.engie.ro"}),
    operations=(
        LOGIN,
        REFRESH,
        PLACES,
        DIVISIONS,
        CONTRACTS,
        BALANCE,
        HISTORY_ONLY,
        HISTORY,
    ),
    facts=Facts,
    collect=collect,
)

if __name__ == "__main__":
    sys.exit(run(PROVIDER))
