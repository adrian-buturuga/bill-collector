"""Can two Vodafone services be read side by side? ``vodafone.py --two``.

``customerBill`` answers for the identity that was selected on the website when the tokens were
made. So the owner copies one pair of tokens with each service selected, and this run sees
whether the two pairs live side by side and whether renewing keeps each on its own service.
Only counts, yes/no answers and fixed words are kept.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import vodafone
from common import OUTPUT, Outcome, Pause, Provider, Recorder, StoppedError, amount, attempt
from common import dicts, run, text_of

_TOKENS = ("accessToken", "refreshToken")
_SERVICES = (1, 2)
_UNITS = ("lei", "ron", "eur")
_UNIT_WORDS = (*_UNITS, "missing", "other")
_AGAINST = ("below", "equal", "above")
_IN_COMMON = ("none", "some", "all")
_ORDINALS = ("first", "second")
# After any of these nothing more is asked for either pair; anything else concerns one pair.
_ENDS_RUN = frozenset(
    {
        Outcome.BOT_PROTECTION,
        Outcome.WEB_PAGE,
        Outcome.TOO_MANY,
        Outcome.NETWORK,
        Outcome.LIMIT,
    }
)


# --- What is kept ---


@dataclass(slots=True)
class Renewal:
    """One renewal of a pair; ``None`` means not determined."""

    pause_hours: int
    outcome: Outcome = Outcome.OK
    new_refresh_token: bool | None = None
    # Whether ``userinfo`` then named the same billing account as the first time.
    same_billing_account: bool | None = None


@dataclass(frozen=True, slots=True)
class Stop:
    """Where a pair stopped working."""

    at: str
    outcome: Outcome
    renewal: int
    pause_hours: int


@dataclass(slots=True)
class Bills:
    """What the bills of one pair are like."""

    outcome: Outcome
    count: int | None = None
    left_is_smaller_of_due_and_balance: int = 0
    left_is_something_else: int = 0
    left_due_or_balance_unclear: int = 0
    balance_against_newest_bill: str | None = None
    same_financial_account: bool | None = None
    units: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Pair:
    """One pasted pair of tokens."""

    service: int
    renewals: list[Renewal] = field(default_factory=list)
    stopped: Stop | None = None
    bills: Bills | None = None
    billing_account_in_contact_roles: bool | None = None
    longest_pause_hours: int | None = None
    read_after_waiting: Outcome | None = None
    same_billing_account_after_waiting: bool | None = None


@dataclass(slots=True)
class TwoFacts:
    """Counts, yes/no answers and fixed words."""

    complete: bool = False
    ended_early: Outcome | None = None
    billing_accounts_differ: bool | None = None
    bill_ids_in_common: str | None = None
    ban_roles: int | None = None
    ban_roles_with_number: int | None = None
    pairs: list[Pair] = field(default_factory=list)


# --- The bills, seen as relations only ---


def _value(value: Any) -> Decimal | None:
    """An amount, given as itself or as an object with a ``value``."""
    return amount(value.get("value") if isinstance(value, dict) else value)


def _balance(bill: dict[str, Any]) -> Any:
    """``accountBalance``, wherever in the bill it is."""
    return next((part["accountBalance"] for part in dicts(bill) if "accountBalance" in part), None)


def _unit(part: Any) -> str:
    unit = text_of(part.get("unit")).casefold() if isinstance(part, dict) else ""
    if not unit:
        return "missing"
    return unit if unit in _UNITS else "other"


def _day(bill: dict[str, Any]) -> tuple[int, ...] | None:
    """The date of a bill as year, month and day."""
    text = text_of(bill.get("billDate"))
    if found := re.match(r"(\d{4})-(\d\d)-(\d\d)", text, re.ASCII):
        return tuple(map(int, found.groups()))
    if found := re.match(r"(\d\d)\.(\d\d)\.(\d{4})", text, re.ASCII):
        return tuple(map(int, reversed(found.groups())))
    return None


def _only(values: Iterable[Any]) -> Any:
    """The one value they all have; ``None`` if they differ or there are none."""
    found = set(values)
    return found.pop() if len(found) == 1 else None


def _balance_against_newest(bills: list[dict[str, Any]]) -> str | None:
    days = [_day(bill) for bill in bills]
    known = [day for day in days if day is not None]
    if not known or len(known) != len(days):
        return None
    newest = [bill for bill, day in zip(bills, days, strict=True) if day == max(known)]
    due = _only(_value(bill.get("amountDue")) for bill in newest)
    balance = _only(_value(_balance(bill)) for bill in newest)
    if due is None or balance is None:
        return None
    return _AGAINST[1 + (balance > due) - (balance < due)]


def _financial_account(bill: dict[str, Any]) -> str:
    part = bill.get("financialAccount")
    return text_of(part.get("id")) if isinstance(part, dict) else ""


def _describe_bills(bills: list[dict[str, Any]]) -> Bills:
    found = Bills(Outcome.OK, len(bills))
    units: set[str] = set()
    for bill in bills:
        due, left = _value(bill.get("amountDue")), _value(bill.get("leftToPay"))
        balance = _value(_balance(bill))
        units.update(_unit(bill.get(name)) for name in ("amountDue", "leftToPay"))
        if due is None or left is None or balance is None:
            found.left_due_or_balance_unclear += 1
        elif left == min(due, balance):
            found.left_is_smaller_of_due_and_balance += 1
        else:
            found.left_is_something_else += 1
    found.units = sorted(units)
    found.balance_against_newest_bill = _balance_against_newest(bills)
    accounts = [_financial_account(bill) for bill in bills]
    if accounts and all(accounts):
        found.same_financial_account = len(set(accounts)) == 1
    return found


def _ids(bills: list[dict[str, Any]]) -> set[str] | None:
    """The IDs of the bills, in memory only; ``None`` unless every bill has one."""
    found = [text_of(bill.get("id")) for bill in bills]
    return set(found) if found and all(found) else None


def _in_common(first: set[str] | None, second: set[str] | None) -> str | None:
    if first is None or second is None:
        return None
    if first == second:
        return "all"
    return "some" if first & second else "none"


# --- The run ---


@dataclass(slots=True)
class _Side:
    """A pair while it is in use. None of this is written."""

    facts: Pair
    tokens: dict[str, str] = field(repr=False)
    account: str = field(default="", repr=False)
    ids: set[str] | None = field(default=None, repr=False)

    @property
    def works(self) -> bool:
        return self.facts.stopped is None

    def stop(self, at: str, outcome: Outcome) -> None:
        last = self.facts.renewals[-1]
        self.facts.stopped = Stop(at, outcome, len(self.facts.renewals), last.pause_hours)


class _TwoRun:
    def __init__(self, facts: TwoFacts) -> None:
        self.facts = facts
        self.sides: list[_Side] = []
        self.roles: set[str] | None = None

    async def renew(self, recorder: Recorder, side: _Side, hours: int = 0) -> bool:
        """Renew one pair, once. A refusal ends this pair only."""
        recorder.entered = side.tokens
        renewal = Renewal(hours)
        side.facts.renewals.append(renewal)
        try:
            renewal.new_refresh_token = await vodafone._renew(recorder)
        except StoppedError as stopped:
            renewal.outcome = stopped.outcome
            if stopped.outcome in _ENDS_RUN:
                raise
            side.stop(vodafone.REFRESH, stopped.outcome)
            return False
        side.tokens = recorder.entered
        return True

    async def get(
        self, recorder: Recorder, side: _Side, operation: str, url: str, **request: Any
    ) -> tuple[Any, Outcome]:
        """Read one part with the tokens of this pair. A refused session ends the pair."""
        recorder.entered = side.tokens
        try:
            answer, outcome = await vodafone._get(recorder, operation, url, **request)
        except StoppedError as stopped:
            if stopped.outcome in _ENDS_RUN:
                raise
            answer, outcome = None, stopped.outcome
        status = recorder.calls[-1]["http_status"]
        # A 403 on a single part costs that part; on ``userinfo`` it is the pair itself.
        if status == 401 or (status == 403 and operation == vodafone.USERINFO):
            side.stop(operation, outcome)
        return answer, outcome

    async def account(self, recorder: Recorder, side: _Side) -> tuple[str, Outcome]:
        """The billing account this pair answers for, in memory only."""
        answer, outcome = await self.get(recorder, side, vodafone.USERINFO, vodafone.USERINFO_URL)
        found = text_of(answer.get("vfOdsBan")) if isinstance(answer, dict) else ""
        return found, outcome

    async def contact_roles(self, recorder: Recorder, side: _Side) -> None:
        answer, outcome = await self.get(recorder, side, vodafone.ROLES, vodafone.ROLES_URL)
        if outcome is not Outcome.OK:
            return
        accounts = [
            role for role in dicts(answer) if str(role.get("entityClass", "")).casefold() == "ban"
        ]
        numbers = []
        for role in accounts:
            ban = role.get("ban")
            number = text_of(ban.get("crmBanFaId")) if isinstance(ban, dict) else ""
            if re.fullmatch(r"\d+", number, re.ASCII):
                numbers.append(number)
        self.facts.ban_roles = len(accounts)
        self.facts.ban_roles_with_number = len(numbers)
        self.roles = set(numbers)

    async def bills(self, recorder: Recorder, side: _Side) -> None:
        # The server ignores ``banId``; the website sends it, so it is sent here too.
        params = {"banId": side.account} if side.account else {}
        answer, outcome = await self.get(
            recorder, side, vodafone.BILLS, vodafone.BILLS_URL, params=params
        )
        if outcome is Outcome.OK and answer is not None and not isinstance(answer, list):
            outcome = Outcome.NOT_UNDERSTOOD
        if outcome is not Outcome.OK:
            side.facts.bills = Bills(outcome)
            return
        bills = [bill for bill in answer or [] if isinstance(bill, dict)]
        side.facts.bills = _describe_bills(bills)
        side.ids = _ids(bills)

    async def first_reading(self, recorder: Recorder, side: _Side) -> None:
        if not await self.renew(recorder, side):
            return
        side.account, _ = await self.account(recorder, side)
        if side.works and side.facts.service == 1:
            await self.contact_roles(recorder, side)
        if side.works:
            await self.bills(recorder, side)

    async def second_reading(self, recorder: Recorder, side: _Side) -> None:
        if side.works and await self.renew(recorder, side):
            found, _ = await self.account(recorder, side)
            if found and side.account:
                side.facts.renewals[-1].same_billing_account = found == side.account

    async def read(self, recorder: Recorder) -> None:
        for side in self.sides:
            await self.first_reading(recorder, side)
        for side in self.sides:
            await self.second_reading(recorder, side)

    def compare(self) -> None:
        """What the two pairs, and the contact roles, say about each other."""
        first, second = self.sides
        if first.account and second.account:
            self.facts.billing_accounts_differ = first.account != second.account
        self.facts.bill_ids_in_common = _in_common(first.ids, second.ids)
        for side in self.sides:
            if side.account and self.roles is not None:
                side.facts.billing_account_in_contact_roles = side.account in self.roles

    def conclude(self, recorder: Recorder) -> None:
        """Note how the run stands. No shapes: only the facts are wanted."""
        recorder.answers.clear()
        ended = recorder.ended
        self.facts.ended_early = None if ended is Outcome.OK else ended
        read = all(s.facts.bills and s.facts.bills.outcome is Outcome.OK for s in self.sides)
        self.facts.complete = recorder.complete and read

    async def collect(self, recorder: Recorder) -> TwoFacts:
        pasted = recorder.entered
        self.sides = [
            _Side(Pair(n), {name: pasted[f"{name}{n}"] for name in _TOKENS}) for n in _SERVICES
        ]
        self.facts.pairs = [side.facts for side in self.sides]
        await attempt(recorder, self.read(recorder))
        self.compare()
        self.conclude(recorder)
        return self.facts

    async def wait(self, recorder: Recorder) -> None:
        for side in self.sides:
            if side.works:
                side.facts.longest_pause_hours = 0
        for hours in vodafone.HOURS:
            working = [side for side in self.sides if side.works]
            if not working:
                return
            await recorder.pause(hours * 3600)
            for side in working:
                service = side.facts.service
                if await self.renew(recorder, side, hours):
                    side.facts.longest_pause_hours = hours
                    print(f"Service {service} still works after {hours} hours.")
                else:
                    print(f"Service {service} stopped working after {hours} hours.")
        for side in self.sides:
            if side.works:
                found, side.facts.read_after_waiting = await self.account(recorder, side)
                if found and side.account:
                    side.facts.same_billing_account_after_waiting = found == side.account

    async def how_long(self, recorder: Recorder) -> None:
        """Renew both after longer and longer pauses; keep what was learned, however it ends."""
        print("\nNow waiting, to see how long both last: renewals after 1, 2, 4 and 8 hours,")
        print("15 hours in all. Keep the computer awake. Press Ctrl+C to stop; a second file")
        print("is written when the waiting ends.")
        try:
            await attempt(recorder, self.wait(recorder))
        finally:
            self.conclude(recorder)


# --- The sentence at the end ---


def _when(stop: Stop) -> str:
    if stop.pause_hours:
        moment = f"after a pause of {stop.pause_hours} hours"
        if stop.at == vodafone.REFRESH:
            return f"at the renewal {moment}"
        return f"at {stop.at} {moment}"
    ordinal = _ORDINALS[stop.renewal - 1]
    if stop.at == vodafone.REFRESH:
        return f"at its {ordinal} renewal"
    return f"at {stop.at} after its {ordinal} renewal"


def _moved(pair: Pair) -> bool:
    same = [renewal.same_billing_account for renewal in pair.renewals]
    return False in (*same, pair.same_billing_account_after_waiting)


def _shown_to_work(pair: Pair) -> bool:
    """Its bills were read, and it answered for its account every time it was asked again."""
    read = pair.bills is not None and pair.bills.outcome is Outcome.OK
    later = len(pair.renewals) > 1 and pair.renewals[1].same_billing_account is True
    waited = pair.read_after_waiting is None or pair.same_billing_account_after_waiting is True
    return read and later and waited


def conclusion(facts: TwoFacts) -> str:
    """One plain sentence: the answer, or which pair stopped working and when."""
    stopped = [
        f"service {pair.service} stopped working {_when(pair.stopped)} ({pair.stopped.outcome})"
        for pair in facts.pairs
        if pair.stopped
    ]
    if stopped:
        sentence = " and ".join(stopped)
        return f"{sentence[0].upper()}{sentence[1:]}."
    if moved := [pair.service for pair in facts.pairs if _moved(pair)]:
        return (
            f"Service {moved[0]} moved to another billing account after a renewal, so the two "
            "services cannot be read side by side."
        )
    early = facts.ended_early
    if facts.billing_accounts_differ and all(map(_shown_to_work, facts.pairs)):
        but = f", but the waiting ended early ({early})" if early else ""
        return f"Both services can be read side by side{but}."
    if early:
        return (
            f"The run ended early ({early}), so it is not known whether both services can be "
            "read side by side."
        )
    if facts.billing_accounts_differ is False:
        return (
            "Both pairs answer for the same billing account, so two services were not read "
            "side by side."
        )
    return "It is not clear whether both services can be read side by side: see the file."


# --- Asking and running ---


def ask() -> dict[str, str] | None:
    """Ask for both pairs, then wait until the tab is closed. Nothing is shown."""
    pasted = []
    for service in _SERVICES:
        tokens = vodafone.ask(f"the text copied with service {service} selected")
        if tokens is None:
            return None
        pasted.append(tokens)
    if any(pasted[0][name] == pasted[1][name] for name in _TOKENS):
        print("That is the same pair twice. Select the other service and copy again.")
        print("Nothing was sent.")
        return None
    print("Close the vodafone.ro tab without signing out, then press Enter to start.")
    with vodafone.keys() as key:
        vodafone.read_pasted(key)
    return {f"{name}{n}": pasted[n - 1][name] for n in _SERVICES for name in _TOKENS}


def provider(facts: TwoFacts, *, how_long: bool) -> Provider[TwoFacts]:
    """The run over two pairs, which fills ``facts``."""
    steps = _TwoRun(facts)

    async def wait(recorder: Recorder) -> None:
        await steps.how_long(recorder)

    afterwards: Callable[[Recorder], Awaitable[None]] | None = wait if how_long else None
    return Provider(
        id="vodafone-two",
        name=vodafone.PROVIDER.name,
        hosts=vodafone.PROVIDER.hosts,
        operations=vodafone.PROVIDER.operations,
        partial=True,
        facts=(TwoFacts, Pair, Renewal, Stop, Bills),
        collect=steps.collect,
        words=(*_UNIT_WORDS, *_AGAINST, *_IN_COMMON),
        ask=ask,
        intro=(
            "It checks whether two services can be read side by side. It never asks for your\n"
            "password: it takes the tokens of two browser sessions, renews each twice and only\n"
            "reads. See docs/discovery/README.md first."
        ),
        afterwards=afterwards,
        rewrite=how_long,
    )


def main(
    *,
    how_long: bool,
    transport: httpx.AsyncBaseTransport | None = None,
    pause: Pause = asyncio.sleep,
    folder: Path = OUTPUT,
) -> int:
    """Run the check and end with its answer. Only tests replace the defaults."""
    facts = TwoFacts()
    chosen = provider(facts, how_long=how_long)
    code = run(chosen, transport=transport, pause=pause, folder=folder)
    if facts.pairs and code != 130:
        print(f"\n{conclusion(facts)}")
    return code
