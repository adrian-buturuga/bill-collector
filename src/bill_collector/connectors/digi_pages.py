"""Reading the pages of Digi's account site.

A page is recognised by its structure, never by words in it; the words that are read are the two
headings of the list of bills and the labels of a bill's details. What is missing or unfamiliar
is an error, never "nothing to pay".

What is looked for is adapted from mbaciu/ha-digi-ro (MIT), which builds on
HAForgeLabs/utilitati_romania (MIT); see THIRD_PARTY_NOTICES.md.
"""

import html
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date

from bill_collector.connectors.common import believable, format_changed
from bill_collector.connectors.pages import Element
from bill_collector.domain.money import Money

_CURRENCY = "RON"
_CURRENT = "facturi curente"
_PAID = "facturi achitate"
_PAID_WORDS = frozenset({"achitat\u0103", "achitata"})
_PHONE_SELECTS = frozenset(
    {
        "form-my-account-2fa-send-phone",
        "phone",
        "phone-number-confirm",
        "form-phone-number-confirm",
    }
)
_HASH = re.compile(r"\b[a-f0-9]{32}\b", re.IGNORECASE)
_NEAR_PHONE = re.compile(
    r"(?:phone|form-phone-number-confirm|phone-number-confirm)[^a-f0-9]{0,40}([a-f0-9]{32})",
    re.IGNORECASE,
)
# Values of options and hidden fields that are flags or placeholders, not destinations.
_NO_VALUE = frozenset({"", "0", "-1"})
_FLAGS = _NO_VALUE | {"1", "true", "false"}
_WIDGETS = ("g-recaptcha", "h-captcha", "cf-turnstile")
# On these, an id, class, name or source that names a captcha is one to be solved.
_CHALLENGE_TAGS = ("img", "input", "iframe", "frame")
_AMOUNT = re.compile(r"(-?[0-9]+\.[0-9]{2})\s*(?:LEI|RON)", re.IGNORECASE)
_DATE = re.compile(r"([0-9]{2})-([0-9]{2})-([0-9]{4})")
# The due date alone, or behind a word such as "Scadenta".
_DUE = re.compile(r"(?:[^0-9]*scaden[^0-9]*)?([0-9]{2}-[0-9]{2}-[0-9]{4})", re.IGNORECASE)
_TITLE = re.compile(r"Factura ([^<]{1,60}?) din data de ([0-9./-]+)", re.IGNORECASE)
_BILL_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
_LONGEST_STATUS = 60


def _text(element: Element) -> str:
    return " ".join(" ".join(element.texts()).split())


# --- the pages of the sign-in ---


def login_form(page: Element) -> bool:
    """Whether the page is the form for email and password."""
    names = ("signin-input-email", "signin-input-password")
    return any(
        all(form.find_all("input", name=name) for name in names) for form in page.find_all("form")
    )


def code_page(page: Element) -> bool:
    """Whether the page offers to send a code."""
    if any(
        any(option.attributes.get("value") for option in select.find_all("option"))
        for select in _phone_selects(page)
    ):
        return True
    return any(
        any(part in element.attributes.get("name", "") for part in ("phone", "telefon", "mail"))
        and _HASH.fullmatch(element.attributes.get("value", ""))
        for element in page.find_all("input", type="hidden")
    )


def own_site(page: Element) -> bool:
    """Whether the page links to the signed-in part of the site."""
    signed_in = ("/my-account", "/auth/logout")
    return any(
        link.attributes.get("href", "").removeprefix("https://www.digi.ro").startswith(signed_in)
        for link in page.find_all("a")
    )


@dataclass(frozen=True, slots=True)
class Destination:
    """Somewhere a code can be sent: the form field that names it, and what the owner sees."""

    name: str
    value: str = field(repr=False)
    label: str


def _phone_selects(page: Element) -> list[Element]:
    return [
        select
        for select in page.find_all("select")
        if {select.attributes.get("name"), select.attributes.get("id")} & _PHONE_SELECTS
    ]


def _sms(number: str) -> str:
    """The choice of a phone, showing no more than the end of its number."""
    digits = re.sub(r"\D", "", number)
    return f"SMS ...{digits[-3:]}" if len(digits) >= 3 else "SMS"


def destinations(page: Element) -> list[Destination]:
    """The phones and the email address that a code can be sent to."""
    hidden = page.find_all("input", type="hidden")
    phones: dict[str, Destination] = {}
    for select in _phone_selects(page):
        for option in select.find_all("option"):
            value = option.attributes.get("value", "").strip()
            disabled = "disabled" in option.attributes
            if value not in _NO_VALUE and not disabled and _text(option):
                phones[value] = Destination("phone", value, _sms(_text(option)))
    if not phones and (value := _hidden_phone(page, hidden)):
        phones[value] = Destination("phone", value, "SMS")
    mails = [
        Destination(element.attributes["name"], element.attributes["value"], "E-mail")
        for element in hidden
        if "mail" in element.attributes.get("name", "").casefold()
        and element.attributes.get("value", "") not in _FLAGS
    ]
    return [*phones.values(), *mails[:1]]


def _hidden_phone(page: Element, hidden: list[Element]) -> str:
    """The phone's code word from a hidden field, or else one written beside a phone field."""
    for element in hidden:
        name = element.attributes.get("name", "").casefold()
        value = element.attributes.get("value", "")
        if ("phone" in name or "telefon" in name) and _HASH.fullmatch(value):
            return value
    for element in page.iter():
        attributes = " ".join(f"{key}={value}" for key, value in element.attributes.items())
        for text in (attributes, element.text):
            if found := _NEAR_PHONE.search(text):
                return found.group(1)
    return ""


def addresses(page: Element) -> list[tuple[str, str]]:
    """The addresses to choose from, each as its value and its label."""
    labels = {e.attributes.get("for"): _text(e) for e in page.find_all("label")}
    found: list[tuple[str, str]] = []
    for radio in page.find_all("input", type="radio"):
        value = radio.attributes.get("value", "")
        if "address" in radio.attributes.get("name", "") and value:
            label = labels.get(radio.attributes.get("id", "")) or str(len(found) + 1)
            found.append((value, label))
    return found


def _invisible(element: Element) -> bool:
    """What invisible reCAPTCHA puts into ordinary pages: nothing there is to be solved."""
    attributes = element.attributes
    return (
        element.tag in ("script", "button")
        or attributes.get("type") == "hidden"
        or attributes.get("data-size") == "invisible"
        or "data-badge" in attributes
        or "grecaptcha-badge" in attributes.get("class", "").split()
        or "size=invisible" in attributes.get("src", "")
    )


def _captcha_element(element: Element) -> bool:
    attributes = element.attributes
    named = ["name"]
    if element.tag in _CHALLENGE_TAGS:
        named += ["id", "class", "src"]
    return (
        "data-sitekey" in attributes
        or any("captcha" in attributes.get(key, "").casefold() for key in named)
        or any(widget in attributes.get("class", "").split() for widget in _WIDGETS)
    )


def asks_captcha(page: Element) -> bool:
    """A captcha the visitor has to solve, not only the script or the badge of one."""
    return any(_captcha_element(e) and not _invisible(e) for e in page.find_all())


# --- the list of bills ---


def _is_row(element: Element) -> bool:
    classes = element.attributes.get("class", "").split()
    return "my-account-tbl-row" in classes and "data-invoice-address" in element.attributes


def bill_list(page: Element) -> bool:
    """Whether the page is the list of bills."""
    return any(map(_is_row, page.iter())) or bool(page.find_all("script", id="client-invoices-cfg"))


@dataclass(frozen=True, slots=True)
class Row:
    """A bill of the list. The ID of a paid one comes from the configuration."""

    bill_id: str
    location: str = field(repr=False)
    issued: date
    due: date | None
    amount: Money


@dataclass(frozen=True, slots=True)
class Listing:
    """The bills of the list, and the names of the addresses by their key."""

    current: list[Row]
    paid: list[Row]
    labels: dict[str, str] = field(repr=False)


def _in_order(page: Element) -> Iterator[str | Element]:
    """The texts and the rows of bills, as they stand on the page; no scripts."""
    waiting: list[str | Element] = [page]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str) or _is_row(item):
            yield item
        elif item.tag != "script":
            for child in reversed(item.children):
                waiting += (child.tail, child)
            waiting.append(item.text)


def _sections(page: Element) -> tuple[list[Element], list[Element]]:
    """The rows under the heading of the current bills, and those under that of the paid ones."""
    current: list[Element] = []
    paid: list[Element] = []
    section: list[Element] | None = None
    words: list[str] = []
    for item in _in_order(page):
        if isinstance(item, Element):
            if section is None:
                raise format_changed()
            section.append(item)
            continue
        text = " ".join(item.split()).casefold()
        words.append(text)
        if text.startswith(_CURRENT):
            section = current
        elif text.startswith(_PAID):
            section = paid
    # A section that is announced but whose rows are not found is not an empty one.
    everything = " ".join(" ".join(words).split()).casefold()
    if (_CURRENT in everything) is not bool(current):
        raise format_changed()
    return current, paid


def _cell(row: Element, name: str) -> Element:
    found = row.find_all(cls=name)
    if len(found) != 1:
        raise format_changed()
    return found[0]


def _date(text: str) -> date:
    match = _DATE.fullmatch(text)
    if match is None:
        raise format_changed()
    day, month, year = map(int, match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        raise format_changed() from None


def _money(text: str) -> Money:
    match = _AMOUNT.fullmatch(text)
    if match is None:
        raise format_changed()
    return believable(Money.parse(match[1], _CURRENCY, decimal="."))


def _due_date(description: Element) -> date | None:
    """The date in the span of the description; its form has not been seen."""
    spans = description.find_all("span")
    match = _DUE.fullmatch(_text(spans[0])) if len(spans) == 1 else None
    if match is None:
        return None
    day, month, year = map(int, match[1].split("-"))
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _ids_in(row: Element) -> set[str]:
    return {
        e.attributes["data-invoices-id"] for e in row.iter() if "data-invoices-id" in e.attributes
    }


def _row(element: Element, bill_id: str) -> Row:
    location = element.attributes["data-invoice-address"]
    if not location:
        raise format_changed()
    return Row(
        bill_id=bill_id,
        location=location,
        issued=_date(_text(_cell(element, "date"))),
        due=_due_date(_cell(element, "description")),
        amount=_money(_text(_cell(element, "amount"))),
    )


def _current_row(element: Element) -> Row:
    found = _ids_in(element)
    if len(found) != 1 or not _BILL_ID.fullmatch(bill_id := found.pop()):
        raise format_changed()
    return _row(element, bill_id)


def _configured_id(entry: object) -> str:
    value = entry.get("id") if isinstance(entry, dict) else None
    if type(value) not in (int, str) or not _BILL_ID.fullmatch(str(value)):
        raise format_changed()
    return str(value)


def _configured_ids(page: Element) -> list[str]:
    scripts = page.find_all("script", id="client-invoices-cfg")
    if len(scripts) != 1:
        raise format_changed()
    try:
        entries = json.loads(html.unescape(scripts[0].text.strip()))
    except (ValueError, RecursionError):
        raise format_changed() from None
    if not isinstance(entries, list):
        raise format_changed()
    ids = [_configured_id(entry) for entry in entries]
    if len(set(ids)) != len(ids):
        raise format_changed("conflicting_entries")
    return ids


def read_bills(page: Element) -> Listing:
    """The current and the paid bills, each with its ID.

    A paid row has no ID, so it takes the one at its place in the configuration, without those
    of the current rows. That is only done if both lists are of the same length.
    """
    current_elements, paid_elements = _sections(page)
    current = [_current_row(element) for element in current_elements]
    named = {row.bill_id for row in current}
    others = [number for number in _configured_ids(page) if number not in named]
    if (
        len(named) != len(current)
        or len(others) != len(paid_elements)
        or any(map(_ids_in, paid_elements))
        or not (current or paid_elements)
    ):
        raise format_changed()
    paid = [_row(element, number) for element, number in zip(paid_elements, others, strict=True)]
    labels = {
        option.attributes["id"]: _text(option)
        for option in page.find_all("option")
        if "id" in option.attributes
    }
    return Listing(current, paid, labels)


# --- the details of a bill ---


def _title(page: Element) -> re.Match[str] | None:
    return _TITLE.search(_text(page))


def bill_details(page: Element) -> bool:
    """Whether the page holds the details of a bill."""
    links = page.find_all("a")
    return (
        bool(page.find_all(cls="popup-content-item"))
        or any("/invoices/pdf-download" in link.attributes.get("href", "") for link in links)
        or _title(page) is not None
    )


@dataclass(frozen=True, slots=True)
class Details:
    """What the details of one bill say."""

    number: str = field(repr=False)
    issued: date
    total: Money
    rest: Money
    status: str | None

    @property
    def says_paid(self) -> bool:
        """Whether the status is the word for paid."""
        return (self.status or "").casefold() in _PAID_WORDS


def _labelled(texts: list[str], label: str) -> list[str]:
    """What follows each text that is this label, such as "Total"."""
    return [
        texts[position + 1]
        for position, text in enumerate(texts[:-1])
        if text.rstrip(" :").casefold() == label
    ]


def read_details(page: Element) -> Details:
    """What the details say; without a title, a total and what is left, nothing is read."""
    texts = [" ".join(text.split()) for text in page.texts()]
    title = _title(page)
    total, rest = _labelled(texts, "total"), _labelled(texts, "rest")
    # What is left decides whether money is owed, so it must not be said twice differently.
    if title is None or not total or len(set(rest)) != 1:
        raise format_changed()
    status = _labelled(texts, "status")
    return Details(
        number=title[1].strip(),
        issued=_date(title[2]),
        total=_money(total[0]),
        rest=_money(rest[0]),
        status=status[0][:_LONGEST_STATUS] if status else None,
    )
