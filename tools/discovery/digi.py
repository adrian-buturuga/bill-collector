"""Learn what Digi Romania's account pages look like, without keeping any data from them.

The requests, the sign-in with a code and what is looked for on the pages are adapted from
mbaciu/ha-digi-ro (MIT), which builds on HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import html
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from common import Outcome, Provider, Recorder, Redirect, StoppedError, UnreadableError
from common import amount, cookie_name, prompt, run, text_of
from shape import OTHER_KEY, PAGE_TAGS, STATUS_FIELDS, page_name, shape, words

from bill_collector.connectors.pages import Element, PageError, parse

BASE = "https://www.digi.ro"
LOGIN_URL = f"{BASE}/auth/login?redirectTo=%2F"
SEND_URL = f"{BASE}/api-post-2fa-send-code"
VALIDATE_URL = f"{BASE}/api-post-2fa-validate-code"
ADDRESS_URL = f"{BASE}/auth/address-select?redirectTo=%2F"
CONFIRM_URL = f"{BASE}/store/address-confirm-existing"
INVOICES_URL = f"{BASE}/my-account/invoices"
DETAILS_URL = f"{BASE}/my-account/invoices/details"

LOGIN = "sign-in"
SEND = "send the code"
CHECK = "check the code"
ADDRESSES = "addresses"
CONFIRM = "choose the address"
INVOICES = "bills"
DETAILS = "bill details"

_HEADERS = {
    "User-Agent": "DiscoveryScript/1.0",
    "Origin": BASE,
    "Referer": BASE,
    "Accept": "text/html, application/json, */*",
    "Accept-Language": "ro-RO,ro;q=0.9,en;q=0.8",
}
_FORM = "application/x-www-form-urlencoded; charset=UTF-8"
# At these steps every redirect is followed. At the others only one that concerns the sign-in:
# the page it would lead to is of no use, and might not be recognised.
_FOLLOW_ALL = frozenset({LOGIN, INVOICES, DETAILS})
_MAX_REDIRECTS = 5
_ARCHIVED_CHECKED = 3
# Something that Digi's own pages have; a challenge from bot protection has none of it.
_OWN_MARKS = (
    "signin-input",
    "my-account",
    "myaccount2fa",
    "2fa",
    "address-",
    "client-invoices",
    "data-invoice",
    "factura",
    "popup-content",
)
_PHONE_SELECTS = frozenset(
    {
        "form-my-account-2fa-send-phone",
        "phone",
        "phone-number-confirm",
        "form-phone-number-confirm",
    }
)
_HASH = re.compile(r"\b[a-f0-9]{32}\b", re.IGNORECASE)
_TITLE = re.compile(r"Factura ([^<]{1,60}?) din data de ([0-9./-]{6,10})", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class CookieFact:
    """A cookie without its value."""

    name: str
    lifetime_days: int | None


@dataclass(slots=True)
class Match:
    """How often the details of a bill said the same as its row."""

    checked: int = 0
    same_number: int = 0
    same_date: int = 0
    same_amount: int = 0


@dataclass(slots=True)
class Facts:
    """Counts, yes/no answers and names from the pages; ``None`` means not determined."""

    complete: bool = False
    captcha_asked: bool | None = None
    protection_mark_seen: bool = False
    steps: list[str] = field(default_factory=list)
    code_destinations: list[str] = field(default_factory=list)
    current_rows: int | None = None
    archived_rows: int | None = None
    cfg_ids: int | None = None
    cfg_agrees_with_rows: bool | None = None
    current_ids_in_cfg: bool | None = None
    current_heading_found: bool | None = None
    archive_heading_found: bool | None = None
    details_current: Match = field(default_factory=Match)
    details_archived: Match = field(default_factory=Match)
    archived_left_zero: bool | None = None
    status_words: list[str] = field(default_factory=list)
    amount_formats: list[str] = field(default_factory=list)
    date_formats: list[str] = field(default_factory=list)
    addresses: int | None = None
    address_keys: list[str] = field(default_factory=list)
    cookies: list[CookieFact] = field(default_factory=list)
    outlines: dict[str, list[Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Destination:
    """Somewhere a code can be sent, as the page names it."""

    kind: str
    name: str
    value: str = field(repr=False)
    label: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class _Row:
    bill_id: str
    key: str
    date: str
    description: str
    amount: str


# --- Requests ---


def read_reply(body: bytes) -> tuple[Any, bool]:
    """A JSON reply or a page, and whether the reply says that it did not work."""
    text = body.decode("utf-8", errors="replace").removeprefix("\ufeff")
    if not text.strip():
        return None, False
    try:
        if text.lstrip().startswith(("{", "[")):
            data = json.loads(text)
            return data, isinstance(data, dict) and not data.get("success", True)
        return parse(text), False
    except (PageError, ValueError, RecursionError):
        raise UnreadableError from None


def _own_page(body: str) -> bool:
    return not body.lstrip().startswith(("{", "[")) and any(mark in body for mark in _OWN_MARKS)


def _step(path: str) -> str:
    known = {"/auth/2fa": "two factor", "/auth/address-select": "address select", "/": "home"}
    known["/auth/login"] = "login"
    return known.get(path, "account" if path.startswith("/my-account") else "other")


# --- Recognising a page by its structure, never by words in it ---


def _login_form(page: Element) -> bool:
    names = ("signin-input-email", "signin-input-password")
    return any(
        all(form.find_all("input", name=name) for name in names) for form in page.find_all("form")
    )


def _code_form(page: Element) -> bool:
    if any(
        {select.attributes.get("name"), select.attributes.get("id")} & _PHONE_SELECTS
        and any(option.attributes.get("value") for option in select.find_all("option"))
        for select in page.find_all("select")
    ):
        return True
    return any(
        any(part in element.attributes.get("name", "") for part in ("phone", "telefon", "mail"))
        and _HASH.fullmatch(element.attributes.get("value", ""))
        for element in page.find_all("input", type="hidden")
    )


def _address_choice(page: Element) -> bool:
    radios = page.find_all("input", type="radio")
    return any(
        "address" in radio.attributes.get("name", "") and radio.attributes.get("value")
        for radio in radios
    ) or any(
        option.attributes.get("id", "").startswith("address-") for option in page.find_all("option")
    )


def _bill_list(page: Element) -> bool:
    rows = page.find_all(cls="my-account-tbl-row")
    return any("data-invoice-address" in row.attributes for row in rows) or bool(
        page.find_all("script", id="client-invoices-cfg")
    )


def _bill_details(page: Element) -> bool:
    links = page.find_all("a")
    return bool(page.find_all(cls="popup-content-item")) or any(
        "/my-account/invoices/pdf-download" in link.attributes.get("href", "") for link in links
    )


# What each step expects, also when the session or the code was not accepted.
_EXPECTED: dict[str, tuple[Callable[[Element], bool], ...]] = {
    LOGIN: (_login_form, _code_form, _address_choice, _bill_list),
    SEND: (_code_form,),
    CHECK: (_login_form, _code_form, _address_choice),
    ADDRESSES: (_login_form, _address_choice),
    CONFIRM: (_address_choice,),
    INVOICES: (_login_form, _bill_list),
    DETAILS: (_login_form, _bill_details),
}


def _recognised(operation: str) -> Callable[[Element], bool]:
    return lambda page: any(check(page) for check in _EXPECTED[operation])


async def _visit(
    recorder: Recorder,
    operation: str,
    method: str,
    url: str,
    *,
    login: bool = False,
    **request: Any,
) -> tuple[Any, list[str]]:
    """Make a request and follow its redirects, one at a time.

    Returns the answer and the paths that were redirected to. A redirect that is not followed
    gives no answer, only its path. Anything that did not work stops the run.
    """
    paths: list[str] = []
    for _ in range(_MAX_REDIRECTS + 1):
        headers = _HEADERS | ({"Content-Type": _FORM} if method == "POST" else {})
        found = await recorder.call(
            operation,
            method,
            url,
            reader=read_reply,
            login=login,
            own_page=_own_page,
            recognised=_recognised(operation),
            headers=headers | request.get("headers", {}),
            **{key: value for key, value in request.items() if key != "headers"},
        )
        outcome = recorder.calls[-1]["outcome"]
        if outcome is not Outcome.OK:
            raise StoppedError(outcome)
        if not isinstance(found, Redirect):
            return found, paths
        url, method, login, request = found.url, "GET", False, {}
        paths.append(httpx.URL(url).path)
        if operation not in _FOLLOW_ALL and not paths[-1].startswith("/auth/"):
            return None, paths
    raise StoppedError(Outcome.HTTP_ERROR)


def _page(found: Any) -> Element:
    return found if isinstance(found, Element) else Element("[document]")


# --- Reading the pages ---


def _text(element: Element) -> str:
    return " ".join(" ".join(element.texts()).split())


def _is_login_page(page: Element) -> bool:
    return bool(page.find_all("input", name="signin-input-password"))


def _asks_captcha(page: Element) -> bool:
    """A captcha the visitor has to solve, not only the script of one."""
    widgets = ("g-recaptcha", "h-captcha", "cf-turnstile")
    return any(
        "data-sitekey" in element.attributes
        or "captcha" in element.attributes.get("name", "").casefold()
        or any(widget in element.attributes.get("class", "").split() for widget in widgets)
        for element in page.find_all()
        if element.tag != "script"
    )


def _destinations(page: Element) -> list[_Destination]:
    hidden = page.find_all("input", type="hidden")
    phones: dict[str, _Destination] = {}
    for select in page.find_all("select"):
        if {select.attributes.get("name"), select.attributes.get("id")} & _PHONE_SELECTS:
            for option in select.find_all("option"):
                value = option.attributes.get("value", "").strip()
                if value and _text(option):
                    phones[value] = _Destination("sms", "phone", value, _text(option))
    if not phones:
        value = _hidden_phone(page, hidden)
        if value:
            phones[value] = _Destination("sms", "phone", value)
    mails = [
        _Destination("email", element.attributes["name"], element.attributes["value"])
        for element in hidden
        if "mail" in element.attributes.get("name", "").casefold()
        and element.attributes.get("value")
    ]
    return [*phones.values(), *mails[:1]]


def _hidden_phone(page: Element, hidden: list[Element]) -> str:
    """The phone's code word from a hidden field, or else the only one near the word "sms"."""
    for element in hidden:
        name = element.attributes.get("name", "").casefold()
        value = element.attributes.get("value", "")
        if ("phone" in name or "telefon" in name) and _HASH.fullmatch(value):
            return value
    elements = list(page.iter())
    everything = " ".join(
        text for e in elements for text in (e.text, e.tail, *e.attributes.values())
    )
    found = set(_HASH.findall(everything))
    mail = any("mail" in e.attributes.get("name", "").casefold() for e in hidden)
    return found.pop() if len(found) == 1 and not mail and "sms" in everything.casefold() else ""


def _offer(number: int, place: _Destination) -> str:
    if place.kind == "email":
        return f"  {number}) e-mail"
    digits = re.sub(r"\D", "", place.label)
    ending = f" ending {digits[-3:]}" if len(digits) >= 3 else ""
    return f"  {number}) text message to the number{ending}"


def _radios(page: Element) -> list[tuple[str, str]]:
    labels = {e.attributes.get("for"): _text(e) for e in page.find_all("label")}
    return [
        (radio.attributes["value"], labels[radio.attributes.get("id")])
        for radio in page.find_all("input", type="radio")
        if radio.attributes.get("value") and labels.get(radio.attributes.get("id"))
    ]


def _cell(row: Element, name: str) -> str:
    found = row.find_all(cls=name)
    return _text(found[0]) if found else ""


def _row(element: Element) -> _Row:
    ids = (e.attributes.get("data-invoices-id", "") for e in element.find_all())
    return _Row(
        bill_id=next(filter(None, ids), ""),
        key=element.attributes["data-invoice-address"],
        date=_cell(element, "date"),
        description=_cell(element, "description"),
        amount=_cell(element, "amount"),
    )


def _configured_ids(page: Element) -> list[str] | None:
    for script in page.find_all("script", id="client-invoices-cfg"):
        try:
            entries = json.loads(html.unescape(script.text.strip()))
        except (ValueError, RecursionError):
            return None
        if isinstance(entries, list):
            found = (text_of(e.get("id")) for e in entries if isinstance(e, dict))
            return [number for number in found if number]
    return None


def _outline(element: Element, depth: int = 0) -> dict[str, Any]:
    """Tag, class and attribute names; never a text or a value."""
    classes = element.attributes.get("class", "").split()
    found: dict[str, Any] = {
        "tag": element.tag if element.tag in PAGE_TAGS else OTHER_KEY,
        "classes": list(dict.fromkeys(map(page_name, classes))),
        "attributes": list(
            dict.fromkeys(page_name(name) for name in element.attributes if name != "class")
        ),
    }
    if element.children and depth < 8:
        found["children"] = _distinct([_outline(child, depth + 1) for child in element.children])
    return found


def _distinct(outlines: list[Any]) -> list[Any]:
    return list({json.dumps(outline): outline for outline in outlines}.values())[:10]


def _containers(page: Element, rows: list[Element]) -> list[Any]:
    wanted = set(map(id, rows))
    parents = [e for e in page.iter() if any(id(child) in wanted for child in e.children)]
    shallow = [Element(e.tag, e.attributes) for e in parents]
    return _distinct([_outline(element) for element in shallow])


def _address_key(key: str, label: str) -> str:
    rest = key.removeprefix("address-")
    if re.fullmatch(r"\d+|[0-9a-fA-F-]{16,}", rest):
        return "id"
    common = set(words(rest.replace("_", " "))) & set(words(label))
    return "made from the address" if common else "unclear"


def _read_addresses(facts: Facts, page: Element, rows: list[_Row], radios: int) -> None:
    labels = {
        option.attributes["id"]: _text(option)
        for option in page.find_all("option")
        if option.attributes.get("id", "").startswith("address-")
        and option.attributes["id"] != "address-all"
    }
    keys = {row.key for row in rows} | labels.keys()
    facts.addresses = max(radios, len(labels), len({row.key for row in rows}))
    facts.address_keys = sorted({_address_key(key, labels.get(key, "")) for key in keys})


def _formats(texts: list[str]) -> list[str]:
    return sorted({str(shape(text)) for text in texts if text})


def _read_bills(
    facts: Facts, page: Element, radios: int
) -> tuple[list[_Row], list[tuple[str, _Row]]]:
    """The facts of the bills page, the current rows and the archived rows with their IDs."""
    elements = page.find_all(cls="my-account-tbl-row")
    elements = [e for e in elements if "data-invoice-address" in e.attributes]
    rows = [_row(element) for element in elements]
    current = [row for row in rows if row.bill_id]
    archived = [row for row in rows if not row.bill_id]
    ids = _configured_ids(page)
    everything = _text(page)
    facts.current_rows, facts.archived_rows = len(current), len(archived)
    facts.current_heading_found = "Facturi curente" in everything
    facts.archive_heading_found = "Facturi achitate" in everything
    if ids is not None:
        facts.cfg_ids = len(ids)
        facts.cfg_agrees_with_rows = bool(rows) and len(ids) == len(rows)
        facts.current_ids_in_cfg = all(row.bill_id in ids for row in current)
    facts.amount_formats = _formats([row.amount for row in rows])
    facts.date_formats = _formats([row.date for row in rows])
    _read_addresses(facts, page, rows, radios)
    for name, wanted in (("current", True), ("archived", False)):
        chosen = [e for e, row in zip(elements, rows, strict=True) if bool(row.bill_id) is wanted]
        facts.outlines[name] = _distinct([_outline(element) for element in chosen])[:3]
    facts.outlines["lists"] = _containers(page, elements)
    # By position, as the reference does; the details then show whether that is right.
    used = {row.bill_id for row in current}
    remaining = [number for number in ids or [] if number not in used]
    return current, list(zip(remaining, archived, strict=False))


def _labelled(texts: list[str], label: str) -> str:
    """The text that follows a label such as "Total"."""
    for position, text in enumerate(texts[:-1]):
        if text.rstrip(" :").casefold() == label:
            return texts[position + 1]
    return ""


def _compare(match: Match, row: _Row, page: Element) -> list[str]:
    """Count what agrees, and return the texts of the details."""
    texts = [" ".join(text.split()) for text in page.texts()]
    title = _TITLE.search(" ".join(texts))
    number, date = title.groups() if title else ("", "")
    total = amount(_labelled(texts, "total"))
    match.checked += 1
    match.same_number += bool(number) and number in row.description
    match.same_date += bool(date) and date == row.date
    match.same_amount += total is not None and total == amount(row.amount)
    return texts


async def _read_details(
    recorder: Recorder, facts: Facts, current: list[_Row], archived: list[tuple[str, _Row]]
) -> None:
    wanted = [(row.bill_id, row, facts.details_current) for row in current]
    wanted += [(number, row, facts.details_archived) for number, row in archived]
    left: list[bool | None] = []
    for number, row, match in wanted:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", number):
            continue
        found, paths = await _visit(
            recorder,
            DETAILS,
            "POST",
            DETAILS_URL,
            params={"invoice_id": number},
            data={"url": f"/my-account/invoices/details?invoice_id={number}", "id": number},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        page = _page(found)
        if any(path.startswith("/auth/") for path in paths) or _is_login_page(page):
            raise StoppedError(Outcome.REFUSED)
        texts = _compare(match, row, page)
        _record_details(facts, page, texts)
        if match is facts.details_archived:
            rest = amount(_labelled(texts, "rest"))
            left.append(None if rest is None else rest == 0)
            if False in left:
                facts.archived_left_zero = False
            else:
                facts.archived_left_zero = None if None in left else True


def _record_details(facts: Facts, page: Element, texts: list[str]) -> None:
    status = _labelled(texts, "status")
    if status:
        shown = str(shape({"status": status}, keep=STATUS_FIELDS)["status"])
        facts.status_words = sorted({*facts.status_words, shown})
    money = [_labelled(texts, label) for label in ("total", "rest")]
    facts.amount_formats = sorted({*facts.amount_formats, *_formats(money)})
    dates = [match.group(2) for match in [_TITLE.search(" ".join(texts))] if match]
    facts.date_formats = sorted({*facts.date_formats, *_formats(dates)})
    if "details" not in facts.outlines:
        facts.outlines["details"] = _distinct([_outline(child) for child in page.children])


# --- The run ---


async def _send_code(recorder: Recorder, facts: Facts, page: Element) -> None:
    """Send one code where the owner says, and check the one code the owner types."""
    places = _destinations(page)
    facts.code_destinations = [place.kind for place in places]
    recorder.secrets.update(place.value for place in places)
    if not places:
        facts.outlines["forms"] = _distinct([_outline(form) for form in page.find_all("form")])
        raise StoppedError(Outcome.NOT_UNDERSTOOD)
    print("\nDigi asks for a code. It can send it to:")
    for number, place in enumerate(places, 1):
        print(_offer(number, place))
    choice = prompt("Send the code where? Type its number, or nothing to stop: ")
    if choice not in map(str, range(1, len(places) + 1)):
        raise StoppedError(Outcome.NO_CODE)
    place = places[int(choice) - 1]
    target = {place.name: place.value}
    _, paths = await _visit(
        recorder, SEND, "POST", SEND_URL, data={"action": "myAccount2FASend"} | target
    )
    facts.steps += [*map(_step, paths), "code sent"]
    code = prompt("Type the code you received (nothing stops): ")
    if not code:
        raise StoppedError(Outcome.NO_CODE)
    recorder.secrets.add(code)
    try:
        found, paths = await _visit(
            recorder,
            CHECK,
            "POST",
            VALIDATE_URL,
            data={"action": "myAccount2FAVerify"} | target | {"code": code},
        )
    except StoppedError as stopped:
        refused = stopped.outcome is Outcome.PROVIDER_ERROR
        raise StoppedError(Outcome.CODE_REFUSED if refused else stopped.outcome) from None
    if isinstance(found, Element) and (_is_login_page(found) or _destinations(found)):
        raise StoppedError(Outcome.CODE_REFUSED)
    facts.steps += [*map(_step, paths), "code accepted"]


async def _sign_in(recorder: Recorder, facts: Facts) -> None:
    found, paths = await _visit(
        recorder,
        LOGIN,
        "POST",
        LOGIN_URL,
        login=True,
        data={
            "signin-input-app": "0",
            "signin-input-email": recorder.email,
            "signin-input-password": recorder.password,
            "signin-submit-button": "",
        },
    )
    page = _page(found)
    facts.steps += map(_step, paths)
    if _is_login_page(page) or paths[-1:] == ["/auth/login"]:
        facts.captcha_asked = _asks_captcha(page)
        raise StoppedError(Outcome.LOGIN_REFUSED)
    facts.captcha_asked = False
    if (paths and paths[-1] == "/auth/2fa") or _destinations(page):
        await _send_code(recorder, facts, page)


async def _choose_address(recorder: Recorder, facts: Facts) -> int:
    """Choose the first address if Digi wants one chosen, and say how many it offered."""
    found, paths = await _visit(recorder, ADDRESSES, "GET", ADDRESS_URL)
    if "/auth/login" in paths:
        raise StoppedError(Outcome.REFUSED)
    radios = _radios(_page(found))
    if not radios:
        facts.steps += map(_step, paths)
        return 0
    value = radios[0][0]
    recorder.secrets.add(value)
    facts.steps.append("address select")
    _, paths = await _visit(
        recorder, CONFIRM, "POST", CONFIRM_URL, data={"address": value, "order-btn-id": ""}
    )
    facts.steps += map(_step, paths)
    return len(radios)


async def _read(recorder: Recorder, facts: Facts) -> None:
    await _sign_in(recorder, facts)
    radios = await _choose_address(recorder, facts)
    found, paths = await _visit(recorder, INVOICES, "GET", INVOICES_URL)
    page = _page(found)
    if any(path.startswith("/auth/") for path in paths) or _is_login_page(page):
        raise StoppedError(Outcome.REFUSED)
    current, archived = _read_bills(facts, page, radios)
    await _read_details(recorder, facts, current, archived[:_ARCHIVED_CHECKED])


def _record_cookies(recorder: Recorder, facts: Facts) -> None:
    for cookie in recorder.client.cookies.jar:
        value = cookie.value or ""
        if len(value) >= 8:
            recorder.secrets.add(value)
        recorder.received.update(words(value))
        recorder.cookie_names.add(cookie.name)
        days = None if cookie.expires is None else round((cookie.expires - time.time()) / 86400)
        facts.cookies.append(CookieFact(cookie_name(cookie.name, recorder.private), days))


async def collect(recorder: Recorder) -> Facts:
    """Sign in once, with at most one code, and read the bills; keep what was learned."""
    facts = Facts()
    try:
        await _read(recorder, facts)
    except StoppedError as stopped:
        recorder.ended = stopped.outcome
    _record_cookies(recorder, facts)
    facts.protection_mark_seen = recorder.marked
    facts.complete = recorder.complete
    return facts


PROVIDER = Provider(
    id="digi",
    name="Digi",
    hosts=frozenset({"www.digi.ro"}),
    operations=(LOGIN, SEND, CHECK, ADDRESSES, CONFIRM, INVOICES, DETAILS),
    facts=(Facts, Match, CookieFact),
    collect=collect,
    words=(
        "sms",
        "email",
        "two factor",
        "code sent",
        "code accepted",
        "address select",
        "account",
        "login",
        "home",
        "other",
        "id",
        "made from the address",
        "unclear",
        "tag",
        "classes",
        "attributes",
        "children",
        "current",
        "archived",
        "details",
        "lists",
        "forms",
    ),
    pages=True,
    intro=(
        "It signs in once, asks Digi for at most one code, sent where you say, and only reads\n"
        "your bills. It never pays anything. If Digi asks which address, it takes the first."
    ),
)

if __name__ == "__main__":
    sys.exit(run(PROVIDER))
