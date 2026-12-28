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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date
from functools import partial

from bill_collector.connectors.common import believable, format_changed
from bill_collector.connectors.pages import Element
from bill_collector.domain.money import Money

_CURRENCY = "RON"
_SECTION = re.compile(r"facturi (curente|achitate)", re.IGNORECASE)
_TITLES = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# The only heading that proves that what stands under it is paid: with a count or "Istoric".
_PLAIN_PAID = re.compile(r"(?:istoric )?facturi achitate(?: ?:? ?\(?[0-9]+\)?)? ?:?", re.IGNORECASE)
_LONGEST_HEADING = 80
_MOST_HEADING_WORDS = 6
# Elements that stand within a line of words, not apart from it.
_INLINE = frozenset({"a", "b", "br", "em", "font", "i", "label", "small", "span", "strong", "u"})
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
_CODE_WORDS = frozenset({"otp", "pin", "2fa"})
# Where one word of a joined name such as "smsPin" or "OTPInput" ends.
_NAME_PARTS = re.compile(r"[^a-zA-Z0-9]+|(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_POSTAL = ("postal", "postcode", "zip")
_WIDGETS = ("g-recaptcha", "h-captcha", "cf-turnstile")
# On these, an id, class, name or source that names a captcha is one to be solved.
_CHALLENGE_TAGS = ("img", "input", "iframe", "frame")
# Commas are taken only where they stand exactly at the thousands, so none can be misread.
_AMOUNT = re.compile(
    r"(-?(?:[1-9][0-9]{0,2}(?:,[0-9]{3})+|[0-9]+)\.[0-9]{2})\s*(?:LEI|RON)", re.IGNORECASE
)
_DATE = re.compile(r"([0-9]{2})-([0-9]{2})-([0-9]{4})")
# The due date and what stands before it. The word is looked for apart: a pattern that also
# named it would take a time that grows with the square of the length.
_DUE = re.compile(r"([^0-9]*)([0-9]{2}-[0-9]{2}-[0-9]{4})")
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


def has_radios(page: Element) -> bool:
    """Whether there is something to choose, understood or not."""
    return bool(page.find_all("input", type="radio"))


def addresses(page: Element) -> list[tuple[str, str]]:
    """The addresses to choose from, each as its value and its label.

    The radios are those named for an address, or else those that have a label.
    """
    labels = {e.attributes.get("for", ""): _text(e) for e in page.find_all("label")}
    labels.pop("", None)
    radios = [r for r in page.find_all("input", type="radio") if r.attributes.get("value")]
    named = [r for r in radios if "address" in r.attributes.get("name", "")]
    chosen = named or [r for r in radios if labels.get(r.attributes.get("id", ""))]
    return [
        (radio.attributes["value"], labels.get(radio.attributes.get("id", "")) or str(number))
        for number, radio in enumerate(chosen, 1)
    ]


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


def names_captcha(page: Element) -> bool:
    """Whether a text that is shown names a captcha."""
    return any(
        "captcha" in text.casefold()
        for element in page.iter()
        for text in (element.tail, "" if element.tag in ("script", "style") else element.text)
    )


def _names_a_code(name: str) -> bool:
    """Whether the name or ID of a field is one for a code, and not for a postal code."""
    parts = [part.casefold() for part in _NAME_PARTS.split(name)]
    joined = "".join(parts)
    if any(word in joined for word in _POSTAL):
        return False
    return "cod" in joined or bool(_CODE_WORDS & set(parts))


def code_field(page: Element) -> bool:
    """Whether there is a field to type a code into."""
    return any(
        element.attributes.get("type") not in ("hidden", "submit", "button")
        and (
            element.attributes.get("autocomplete") == "one-time-code"
            or any(_names_a_code(element.attributes.get(key, "")) for key in ("name", "id"))
        )
        for element in page.find_all("input")
    )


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
    # The paid rows that do not stand directly under their heading; each has to be compared.
    doubtful: list[Row]
    labels: dict[str, str] = field(repr=False)


def _short_texts(page: Element) -> dict[int, str]:
    """The joined text of each element that is short enough to be a heading and holds no bill."""
    found: dict[int, str] = {}
    for element in reversed(list(page.iter())):
        if element.tag == "script":
            found[id(element)] = ""
        elif all(id(child) in found and not _is_row(child) for child in element.children):
            parts = [element.text]
            for child in element.children:
                parts += (found[id(child)], child.tail)
            text = " ".join(" ".join(parts).split())
            if len(text) <= _LONGEST_HEADING:
                found[id(element)] = text
    return found


def _announces(text: str | None, titled: bool) -> str | None:
    """Which list a heading with this text announces, if any; a sentence announces none.

    Outside the elements for headings it has to be written with a capital, as headings are.
    """
    if text is None or len(text.split()) > _MOST_HEADING_WORDS or text.endswith((".", "!", "?")):
        return None
    match = _SECTION.search(text)
    if match is None or not (titled or match[0].startswith("F")):
        return None
    return match[1].casefold()


class _Around:
    """What stands around the elements of a page.

    Everything is worked out once for each element, however many headings stand in it.
    """

    def __init__(self, page: Element) -> None:
        elements = list(page.iter())
        self._parents = {id(child): element for element in elements for child in element.children}
        self._places = {
            id(child): 2 * number + 1
            for element in elements
            for number, child in enumerate(element.children)
        }
        # How many children of each element stand apart from a line.
        self._apart = {
            id(element): sum(child.tag not in _INLINE for child in element.children)
            for element in elements
        }
        self._holding: set[int] = set()  # the elements that are or hold a bill's row
        for element in reversed(elements):
            if _is_row(element) or any(id(child) in self._holding for child in element.children):
                self._holding.add(id(element))
        self._tops: dict[int, Element] = {}
        self._words: dict[int, str] = {}
        self._lines: dict[int, list[str]] = {}

    def _wraps(self, parent: Element, node: Element) -> bool:
        """Whether ``parent`` only wraps ``node`` and words of the same line."""
        if id(parent) in self._holding:
            return False
        return parent.tag in _TITLES or self._apart[id(parent)] == (node.tag not in _INLINE)

    def _top(self, node: Element) -> Element:
        """The outermost wrapper of an element, or itself."""
        passed = []
        while id(node) not in self._tops:
            parent = self._parents.get(id(node))
            if parent is None or not self._wraps(parent, node):
                break
            passed.append(node)
            node = parent
        top = self._tops.get(id(node), node)
        self._tops.update((id(element), top) for element in (*passed, node))
        return top

    def _line(self, holder: Element, place: int) -> str:
        """The words of the line that has this piece of ``holder`` in it.

        The pieces are the text of ``holder`` and then each child and what stands after it.
        A line ends at a child that is not one of running text.
        """
        if id(holder) not in self._lines:
            found: list[str] = []
            line, pieces = [holder.text], 1
            for child in holder.children:
                if child.tag in _INLINE and id(child) not in self._holding:
                    line += (_text(child), child.tail)
                    pieces += 2
                else:
                    found += [" ".join(" ".join(line).split())] * pieces + [""]
                    line, pieces = [child.tail], 1
            self._lines[id(holder)] = found + [" ".join(" ".join(line).split())] * pieces
        return self._lines[id(holder)][place]

    def heading(self, node: Element) -> str:
        """All the words that stand with a heading: in its wrappers and on its line."""
        node = self._top(node)
        parent = self._parents.get(id(node))
        if parent is not None and node.tag in _INLINE:
            return self._line(parent, self._places[id(node)])
        if id(node) not in self._words:
            self._words[id(node)] = _text(node)
        return self._words[id(node)]

    def loose(self, holder: Element, place: int) -> str:
        """The same for a heading that is a text beside elements."""
        return self._line(holder, place) if id(holder) in self._holding else self.heading(holder)


@dataclass(frozen=True, slots=True)
class _Item:
    """A bill's row, the heading of a list or a loose text."""

    kind: str
    element: Element | None = None
    parent: Element | None = None
    text: str = ""


def _in_order(page: Element) -> Iterator[_Item]:
    """What matters for the lists, as it stands on the page; no scripts."""
    short, around = _short_texts(page), _Around(page)
    waiting: list[_Item | tuple[Element, Element | None, bool]] = [(page, None, False)]
    while waiting:
        current = waiting.pop()
        if isinstance(current, _Item):
            yield current
            continue
        element, parent, titled = current
        titled = titled or element.tag in _TITLES
        if _is_row(element):
            yield _Item("row", element, parent)
            continue
        if element.tag == "script":
            continue
        kind = _announces(short.get(id(element)), titled)
        if kind and _is_whole_heading(element, short, titled):
            yield _Item(kind, text=around.heading(element))
            continue
        for position, child in reversed(list(enumerate(element.children))):
            after = partial(around.loose, element, 2 * position + 2)
            waiting += (_loose(child.tail, titled, after), (child, element, titled))
        waiting.append(_loose(element.text, titled, partial(around.loose, element, 0)))


def _is_whole_heading(element: Element, short: dict[int, str], titled: bool) -> bool:
    """Whether an element that announces a list is read as one heading, with all its words.

    One for headings is, and one with words of its own; any other is only the wrapper of the
    element inside it that announces the list too.
    """
    own = (element.text, *(child.tail for child in element.children))
    if element.tag in _TITLES or any(text.strip() for text in own):
        return True
    return not any(_announces(short.get(id(child)), titled) for child in element.children)


def _loose(text: str, titled: bool, words: Callable[[], str]) -> _Item:
    """A text beside elements; ``words`` gives what stands with it, if it is a heading."""
    text = " ".join(text.split())
    kind = _announces(text, titled)
    return _Item(kind, text=words()) if kind else _Item("text", text=text)


def _sections(page: Element) -> tuple[list[Element], list[Element], int]:
    """The current rows, the paid rows, and how many of the latter the layout proves to be paid.

    Paid rows that stand in one run directly under their heading are paid by where they are.
    Once anything comes between, such as a text or another list, only their details can tell.
    """
    current: list[Element] = []
    paid: list[Element] = []
    section: list[Element] | None = None
    paid_list: Element | None = None
    announced = interrupted = False
    proven = 0
    for item in _in_order(page):
        if item.element is not None:
            if section is None:
                raise format_changed()
            if section is paid:
                interrupted = interrupted or (bool(paid) and item.parent is not paid_list)
                proven += not interrupted
                paid_list = item.parent
            section.append(item.element)
            continue
        if item.kind == "curente":
            section, announced = current, True
        elif item.kind == "achitate":
            section = paid
            if not paid:
                # With other words, such as of bills still to pay, only the details can tell.
                interrupted = not _PLAIN_PAID.fullmatch(item.text)
                continue
        if section is paid and (item.kind != "text" or item.text):
            interrupted = True
    # A section that is announced but whose rows are not found is not an empty one.
    if announced and not current:
        raise format_changed()
    return current, paid, proven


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
    try:
        return believable(Money.parse(match[1], _CURRENCY, decimal="."))
    except ValueError:  # more digits than Python turns into a number
        raise format_changed() from None


def _due_date(description: Element) -> date | None:
    """The date in the span of the description; its form has not been seen."""
    spans = description.find_all("span")
    match = _DUE.fullmatch(_text(spans[0])) if len(spans) == 1 else None
    # The date alone, or behind a word such as "Scadenta".
    if match is None or (match[1] and "scaden" not in match[1].casefold()):
        return None
    day, month, year = map(int, match[2].split("-"))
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
    current_elements, paid_elements, proven = _sections(page)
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
    return Listing(current, paid, paid[proven:], labels)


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
