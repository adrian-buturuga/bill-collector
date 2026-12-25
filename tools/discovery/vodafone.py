"""Learn how Vodafone Romania's answers look, without keeping any data from them.

The requests and field names are adapted from RazvanR1/Vodafone (MIT); see
THIRD_PARTY_NOTICES.md. The script never asks for a password: the owner pastes the tokens of
a browser session, as docs/discovery/README.md describes.
"""

import base64
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from common import Outcome, Provider, Recorder, StoppedError, amount, attempt, dicts, run
from common import text_of
from engie import read_json
from shape import STATUS_FIELDS, UNRECOGNISED, shape, words

BASE = "https://authprime.vodafone.ro"
REFRESH_URL = f"{BASE}/dxl-aws-sso/refresh/shopcbuweb"
USERINFO_URL = f"{BASE}/dxl-shop-cbu-customer/userinfo"
ROLES_URL = f"{BASE}/dxl-identity-selector/contact-roles?skipCache=true"
BILLS_URL = f"{BASE}/dxl-ebill/api/customerBill"

REFRESH = "token renewal"
USERINFO = "userinfo"
ROLES = "contact roles"
BILLS = "bills"

HOURS = (1, 2, 4, 8)
_MAX_REFUSALS = 3
_HEADERS = {
    "User-Agent": "DiscoveryScript/1.0",
    "Origin": "https://www.vodafone.ro",
    "Referer": "https://www.vodafone.ro/",
    "Accept": "application/json",
    "Accept-Language": "ro-RO,ro;q=0.9,en;q=0.8",
    "Content-Type": "application/json",
}
_MAX_PASTE = 100_000
_ACCOUNT_CLASSES = ("Ban", "BAN", "Account", "BillingAccount")
_UNITS = ("RON", "LEI", "EUR")
_OPEN = frozenset(
    {"unpaid", "not", "partial", "partially", "overdue", "due"}
    | {"neachitat", "neachitata", "neplatit", "neplatita"}
)
_PAID = frozenset({"paid", "achitat", "achitata", "platit", "platita"})


# --- The pasted tokens ---


class HiddenInputError(Exception):
    """This terminal cannot take input without showing it."""


@contextmanager
def keys() -> Iterator[Callable[[], str]]:
    """Read the keyboard one character at a time, without showing anything.

    Python's ``getpass`` stops at the first line break, and the rest of a longer paste would
    reach the shell and be shown; on Linux it also cuts a line at 4,095 characters. What has
    not been read on leaving is thrown away.
    """
    if not sys.stdin.isatty():
        raise HiddenInputError
    if sys.platform == "win32":
        import msvcrt

        try:
            yield msvcrt.getwch
        finally:
            time.sleep(0.3)
            while msvcrt.kbhit():
                msvcrt.getwch()
                time.sleep(0.001)
    else:
        import termios

        descriptor = sys.stdin.fileno()
        before = termios.tcgetattr(descriptor)
        quiet = termios.tcgetattr(descriptor)
        quiet[3] &= ~(termios.ICANON | termios.ECHO)
        termios.tcsetattr(descriptor, termios.TCSADRAIN, quiet)
        try:
            yield lambda: os.read(descriptor, 1).decode("utf-8", errors="replace")
        finally:
            time.sleep(0.3)
            termios.tcflush(descriptor, termios.TCIFLUSH)
            termios.tcsetattr(descriptor, termios.TCSADRAIN, before)


def _closed(text: str) -> bool:
    """Whether a line break ends the paste: no JSON object is still open."""
    text = text.strip()
    if not text.startswith("{"):
        return True
    if not text.endswith("}"):
        return False
    bare = re.sub(r'"(?:[^"\\\n]|\\.)*+"', "", text)
    return bare.count("{") <= bare.count("}")


def read_pasted(key: Callable[[], str]) -> str:
    """What was pasted or typed, up to Enter after the closing bracket."""
    typed: list[str] = []
    while len(typed) < _MAX_PASTE:
        character = key()
        if character == "\x03":
            raise KeyboardInterrupt
        if character in ("\x04", "\x1a"):
            raise EOFError
        if character in ("\b", "\x7f"):
            del typed[-1:]
        elif character in ("\r", "\n"):
            if _closed("".join(typed)):
                break
            typed.append("\n")
        elif character >= " " or character == "\t":  # not Ctrl+V and other control keys
            typed.append(character)
    return "".join(typed)


def parse_tokens(data: Any) -> dict[str, str] | None:
    """The two tokens, directly or inside ``baseSSO``; ``None`` if they are not both there."""
    if isinstance(data, dict) and "baseSSO" in data:
        data = data["baseSSO"]
    if not isinstance(data, dict):
        return None
    names = ("accessToken", "refreshToken")
    found = {name: data.get(name) for name in names}
    if not all(isinstance(value, str) and value for value in found.values()):
        return None
    return {name: str(found[name]) for name in names}


NOT_THE_TEXT = "That is not the text which the command in docs/discovery/README.md copies."


def pasted_text(what: str) -> str | None:
    """What was pasted, never shown; ``None`` if this terminal cannot hide it."""
    try:
        with keys() as key:
            print(f"Paste {what}, then press Enter (not shown): ", end="")
            sys.stdout.flush()
            text = read_pasted(key)
    except HiddenInputError:
        print("This terminal cannot hide what you paste. Use a normal terminal window.")
        print("Nothing was sent.")
        return None
    print()
    return text


def tokens_in(text: str) -> dict[str, str] | None:
    """The tokens in a pasted text, or ``None``."""
    try:
        return parse_tokens(json.loads(text))
    except (ValueError, RecursionError):
        return None


def ask() -> dict[str, str] | None:
    """Ask for the text copied in the browser; never repeat it."""
    text = pasted_text("the text from the browser")
    if text is None:
        return None
    tokens = tokens_in(text)
    if tokens is None:
        print(NOT_THE_TEXT)
        print("Nothing was sent.")
    return tokens


# --- The run ---


@dataclass(frozen=True, slots=True)
class Account:
    """One billing account, without its ID."""

    found_in: str
    outcome: Outcome
    bills: int | None


@dataclass(slots=True)
class Facts:
    """Counts, yes/no answers and known words; ``None`` means not determined."""

    complete: bool = False
    billing_accounts: int | None = None
    found_in_userinfo_only: int | None = None
    found_in_contact_roles_only: int | None = None
    found_in_both: int | None = None
    roles_with_unknown_class: int | None = None
    renewal_returned_refresh_token: bool | None = None
    accounts_read: int = 0
    accounts_refused: int = 0
    accounts: list[Account] = field(default_factory=list)
    units: list[str] = field(default_factory=list)
    status_words: list[str] = field(default_factory=list)
    left_to_pay_agrees_with_status: int = 0
    left_to_pay_contradicts_status: int = 0
    status_or_left_to_pay_unclear: int = 0
    open_bills: int = 0
    access_token_minutes: int | None = None
    refresh_token_minutes: int | None = None


def lifetime_minutes(token: str) -> int | None:
    """How long the token lasts, if it says so."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return int(round((claims["exp"] - claims.get("iat", time.time())) / 60))
    except (IndexError, KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
        return None


async def _renew(recorder: Recorder) -> bool:
    """Exchange the pair for a new one, which stays in memory only.

    Returns whether a new refresh token came; without one the old one is kept.
    """
    answer = await recorder.call(
        REFRESH,
        "POST",
        REFRESH_URL,
        reader=read_json,
        login=True,
        headers=_HEADERS,
        json=recorder.entered,
    )
    data = answer.get("baseSSO", answer) if isinstance(answer, dict) else None
    access = data.get("accessToken") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(access, str) or not access:
        raise StoppedError(Outcome.NOT_UNDERSTOOD)
    refresh = data.get("refreshToken")
    renewed = isinstance(refresh, str) and bool(refresh)
    recorder.entered = {
        "accessToken": access,
        "refreshToken": str(refresh) if renewed else recorder.entered["refreshToken"],
    }
    recorder.secrets.update(recorder.entered.values())
    return renewed


async def _get(recorder: Recorder, operation: str, url: str, **request: Any) -> tuple[Any, Outcome]:
    """Read one part. Returns why it could not be read, if that concerns this part only.

    A refusal of the whole session, protection, too many requests, a server error and a
    failing network stop the run.
    """
    headers = _HEADERS | {"Authorization": f"Bearer {recorder.entered['accessToken']}"}
    answer = await recorder.call(
        operation,
        "GET",
        url,
        reader=read_json,
        may_refuse=True,
        tolerant=True,
        headers=headers,
        **request,
    )
    outcome: Outcome = recorder.calls[-1]["outcome"]
    status = recorder.calls[-1]["http_status"]
    only_this = 200 <= status < 300 or (400 <= status < 500 and status != 401)
    if outcome is not Outcome.OK and not only_this:
        raise StoppedError(outcome)
    return answer, outcome


async def _accounts(recorder: Recorder, facts: Facts) -> list[tuple[str, str]]:
    """The billing accounts and where each was found. One of the two sources is enough."""
    user, user_read = await _get(recorder, USERINFO, USERINFO_URL)
    roles, roles_read = await _get(recorder, ROLES, ROLES_URL)
    if Outcome.OK not in (user_read, roles_read):
        raise StoppedError(roles_read)
    own = {text_of(user.get("vfOdsBan"))} - {""} if isinstance(user, dict) else set()
    named = {
        text_of(role.get("entityId"))
        for role in dicts(roles)
        if role.get("entityClass") in _ACCOUNT_CLASSES
    } - {""}
    if roles_read is Outcome.OK:
        # Counted only: a class name is the provider's text.
        facts.roles_with_unknown_class = sum(
            isinstance(role, dict) and role.get("entityClass") not in _ACCOUNT_CLASSES
            for role in (roles if isinstance(roles, list) else [roles])
        )
    facts.billing_accounts = len(own | named)
    facts.found_in_userinfo_only = len(own - named)
    facts.found_in_contact_roles_only = len(named - own)
    facts.found_in_both = len(own & named)
    return [
        (account, "both" if account in own & named else USERINFO if account in own else ROLES)
        for account in sorted(own | named)
    ]


def _part(bill: dict[str, Any], name: str) -> dict[str, Any]:
    value = bill.get(name)
    return value if isinstance(value, dict) else {}


def _unit(part: dict[str, Any]) -> str:
    unit = text_of(part.get("unit"))
    if not unit:
        return "missing"
    return unit if unit in _UNITS else "other"


def _says_open(status: str) -> bool | None:
    found = set(words(status))
    if found & _OPEN:
        return True
    return False if found & _PAID else None


def _read_bill(facts: Facts, bill: dict[str, Any]) -> None:
    units = {_unit(_part(bill, name)) for name in ("amountDue", "leftToPay")}
    facts.units = sorted({*facts.units, *units})
    if "paymentStatus" in bill:
        status = bill["paymentStatus"]
        shown = UNRECOGNISED
        if not isinstance(status, dict | list):
            shown = str(shape({"paymentStatus": status}, keep=STATUS_FIELDS)["paymentStatus"])
        facts.status_words = sorted({*facts.status_words, shown})
    value = _part(bill, "leftToPay").get("value")
    left: Decimal | None = amount(value)
    says = _says_open(text_of(bill.get("paymentStatus")))
    facts.open_bills += left is not None and left > 0
    if left is None or says is None:
        facts.status_or_left_to_pay_unclear += 1
    elif says == (left > 0):
        facts.left_to_pay_agrees_with_status += 1
    else:
        facts.left_to_pay_contradicts_status += 1


def _stop_if_refused_often(recorder: Recorder) -> None:
    """One part may be refused; at the third refusal of the run it stops asking."""
    refusals = sum(call["outcome"] is Outcome.REFUSED for call in recorder.calls)
    if refusals >= _MAX_REFUSALS:
        raise StoppedError(Outcome.REFUSED)


async def _read_bills(recorder: Recorder, facts: Facts, account: str, found_in: str) -> None:
    """Read one account. What concerns only it is recorded, and the others are still read."""
    answer, outcome = await _get(recorder, BILLS, BILLS_URL, params={"banId": account})
    # No body at all means no bills; any other shape is not understood.
    if outcome is Outcome.OK and answer is not None and not isinstance(answer, list):
        outcome = Outcome.NOT_UNDERSTOOD
    if outcome is not Outcome.OK:
        facts.accounts_refused += outcome is Outcome.REFUSED
        facts.accounts.append(Account(found_in, outcome, None))
        _stop_if_refused_often(recorder)
        return
    bills = [bill for bill in answer or [] if isinstance(bill, dict)]
    facts.accounts_read += 1
    facts.accounts.append(Account(found_in, outcome, len(bills)))
    for bill in bills:
        _read_bill(facts, bill)


async def _read(recorder: Recorder, facts: Facts) -> None:
    pasted = recorder.entered
    facts.renewal_returned_refresh_token = await _renew(recorder)
    for name, key in (("access", "accessToken"), ("refresh", "refreshToken")):
        minutes = lifetime_minutes(recorder.entered[key])
        setattr(
            facts,
            f"{name}_token_minutes",
            lifetime_minutes(pasted[key]) if minutes is None else minutes,
        )
    for account, found_in in await _accounts(recorder, facts):
        await _read_bills(recorder, facts, account, found_in)


async def collect(recorder: Recorder) -> Facts:
    """Renew the tokens once and read the bills; keep what was learned."""
    facts = Facts()
    await attempt(recorder, _read(recorder, facts))
    unread = any(account.outcome is not Outcome.OK for account in facts.accounts)
    facts.complete = recorder.complete and not unread
    return facts


async def how_long(recorder: Recorder) -> None:
    """Renew after longer and longer pauses, until the first refusal or failure."""
    print("\nNow waiting, to see how long the session lasts: renewals after 1, 2, 4 and")
    print("8 hours, 15 hours in all. Keep the computer awake. Press Ctrl+C to stop.")
    worked = 0
    for hours in HOURS:
        await recorder.pause(hours * 3600)
        try:
            await _renew(recorder)
        except StoppedError as stopped:
            print(f"The renewal after {hours} hours failed: {stopped.outcome}.")
            break
        worked = hours
        print(f"Still works after {hours} hours.")
    print(f"Longest pause that worked: {worked} hours." if worked else "No pause worked.")


PROVIDER = Provider(
    id="vodafone",
    name="Vodafone",
    hosts=frozenset({"authprime.vodafone.ro"}),
    operations=(REFRESH, USERINFO, ROLES, BILLS),
    facts=(Facts, Account),
    collect=collect,
    words=(*_UNITS, "missing", "other", "both"),
    partial=True,
    ask=ask,
    intro=(
        "It never asks for your password. It takes the two tokens of your browser session,\n"
        "renews them once and only reads your bills. See docs/discovery/README.md first."
    ),
    explanations={
        Outcome.LOGIN_REFUSED: (
            "Vodafone refused the tokens. They work only once: sign in again in the browser,\n"
            "copy them again, and close the tab without signing out before pasting."
        )
    },
)


def with_how_long() -> Provider[Facts]:
    """The same run, followed by the test of how long the session lasts."""
    return replace(PROVIDER, afterwards=how_long)


def main(args: list[str]) -> int:
    """Run what the options ask for."""
    if args in ([], ["--how-long"]):
        return run(with_how_long() if args else PROVIDER)
    if sorted(args) in (["--two"], ["--how-long", "--two"]):
        import vodafone_two  # it builds on this module

        return vodafone_two.main(how_long="--how-long" in args)
    print("Usage: vodafone.py [--two] [--how-long]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
