"""Describe the structure of an answer without any of the data in it.

Everything is replaced unless a rule here says otherwise: a value becomes the name of its type
and format, and a key that could be data becomes ``<id>`` or ``<key>``.
"""

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any

# The only fields whose values may ever be kept. "state" is left out: in an address it is a county.
STATUS_FIELDS = frozenset(
    {
        "status",
        "stare",
        "payment_status",
        "paymentStatus",
        "payment_state",
        "paymentState",
        "invoice_status",
        "invoiceStatus",
        "status_factura",
        "statusFactura",
        "stare_factura",
        "stareFactura",
        "paid",
        "achitat",
        "achitata",
    }
)

# These may also be an amount, so a number in them is never shown as a code.
_NOT_CODES = frozenset({"paid", "achitat", "achitata"})


def _word_set(text: str) -> frozenset[str]:
    return frozenset(text.split())


# A status is shown only if it consists of these words, written without diacritics.
_STATUS_WORDS = _word_set(
    """
    achitat achitata achitate achitare neachitat neachitata neachitate platit platita platite
    plata plati neplatit neplatita neplatite incasat incasata neincasat neincasata partial
    partiala restant restanta restante restanti scadent scadenta scadente nescadent nescadenta
    depasit depasita termen curs procesare procesat procesata neprocesat asteptare anulat
    anulata anulate stornat stornata storno emis emisa emise inregistrat inregistrata activ
    activa inactiv inactiva inchis inchisa deschis deschisa necunoscut necunoscuta respins
    respinsa esuat esuata confirmat confirmata neconfirmat neconfirmata expirat expirata
    finalizat finalizata stinsa stins compensat compensata factura facturi sold fara de in la
    cu nu este si da paid unpaid not partially overdue due past open closed pending processing
    processed progress cancelled canceled reversed refunded failed successful success
    completed complete active inactive issued new settled unsettled outstanding cleared
    uncleared payment invoice bill payable to be pay ok error unknown none yes no
    """
)

# Words that say what a field is. They may stay in a field name even if an answer also has
# them as a value, such as the service "electricitate". No names of people or places here.
_FIELD_WORDS = _word_set(
    """
    access account accounts achitat achitata address adresa alias allowed amount app balance
    ballance bill bills building ca city client clients cod code codul company cons consum
    consumption cont contact contract contracte contracts conturi cota county country created
    currency current customer customers data date dates day days de debt denumire description
    detail details detalii device direct distribuitor district divizie division divisions
    document documents due electric electricitate electricity emailed email emisa emitere
    emiterii emission end enel enelid eneltel energie energy entrance error errors exp expires
    external factura facturi field file first flag floor format from full gas gaz gaze group
    has header history holder house iban id idul in index info installation installations
    invoice invoices is issue issued item items label last lei line link list loc local
    locality location locations locul luna maturity message meter mobile mod month name net
    nickname no note nr number numar numarul nume old online order pa paid partener partner
    partners path pay payer payment payments pdf period perioada person phone place places
    plata plati pod poc pocs point postal price profile provider rata reading readings reason
    reference refresh remaining response rest result return ron row rows scadenta self serial
    serie series service services sold source stare start state status street success suma
    supply telefon termen text time tip title to token total tva type types um unit unpaid
    updated url user username utility utilities v valoare value values vat version year zip
    """
)

ID_KEY = "<id>"
OTHER_KEY = "<key>"

# The only words that may appear in a class or attribute name taken from a web page, so that no
# name, number or address can. No names of people or places here.
PAGE_WORDS = _FIELD_WORDS | _word_set(
    """
    2fa abbr achitate active alert align arrow aside auth badge bar block body border bottom box
    btn button calendar card caret cart cb center cell cfg check checkbox chevron cf chl close
    collapse col column config confirm consent container content control cookie copy csrf curente
    dark dashboard details dialog digi disabled display download drop dropdown empty error
    factura facturi fixed flex float focus foot footer for form g grid group head header heading
    hidden hide hover hr hs icon image img in incap info inline inner input invisible js label
    lang large last left lg light link list loader loading locale logo main margin md menu modal
    mobile more my nav nlbi num of offset on open option or order outer overlay padding panel
    pay pdf phpsessid popup primary print pull radio recaptcha redirect remember required right
    row scadenta secondary section select selected send ses sess sessid session show sid signin
    sitekey size sm small sold sortable sub submit success tab table tabs tbl text th thead the
    title to toggle tooltip top tr trusted turnstile up user validate value verify visible visid
    warning wrapper xl xs xsrf
    """
)

# Every tag name that may be shown.
PAGE_TAGS = _word_set(
    """
    a abbr address article aside b body br button caption col dd details dialog div dl dt em
    fieldset figure footer form h1 h2 h3 h4 h5 h6 head header hr i iframe img input label legend
    li link main meta nav ol option p script section select small span strong style sub summary
    sup svg table tbody td template tfoot th thead time tr u ul
    """
)
_LIST = "<list>"
_ITEMS = "<items>"
_MISSING = "<missing>"
_TOO_DEEP = "<too deep>"
_MAX_DEPTH = 40
_MAX_LABEL = 40

_FORMATS = tuple(
    (name, re.compile(pattern, re.ASCII))
    for name, pattern in (
        ("str:empty", r""),
        ("str:bool", r"(?i:true|false)"),
        ("str:date(yyyy-mm-dd)", r"\d{4}-\d\d-\d\d"),
        ("str:date(dd.mm.yyyy)", r"\d\d\.\d\d\.\d{4}"),
        ("str:date(dd/mm/yyyy)", r"\d\d/\d\d/\d{4}"),
        ("str:date(dd-mm-yyyy)", r"\d\d-\d\d-\d{4}"),
        ("str:date(yyyymmdd)", r"(?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"),
        ("str:datetime(yyyy-mm-ddThh:mm)", r"\d{4}-\d\d-\d\dT\d\d:\d\d[\d:.Z+-]*"),
        ("str:datetime(yyyy-mm-dd hh:mm)", r"\d{4}-\d\d-\d\d \d\d:\d\d[\d:.Z+-]*"),
        ("str:datetime(dd.mm.yyyy hh:mm)", r"\d\d\.\d\d\.\d{4} \d\d:\d\d[\d:]*"),
    )
)
_NUMBERS = tuple(
    (name, re.compile(pattern, re.ASCII))
    for name, pattern in (
        ("str:digits", r"[-+]?\d+"),
        ("str:decimal(,)", r"[-+]?\d+,\d+"),
        ("str:decimal(.)", r"[-+]?\d+\.\d+"),
        ("str:decimal(.,)", r"[-+]?\d{1,3}(?:\.\d{3})+,\d+"),
        ("str:decimal(,.)", r"[-+]?\d{1,3}(?:,\d{3})+\.\d+"),
    )
)
_CURRENCY = re.compile(r"\s*(?:lei|ron)$", re.IGNORECASE)
_CURRENCY_MARK = "+currency"
_MINUS_MARK = "+trailing-minus"

UNRECOGNISED = "str:unrecognised-status"
_CODES = tuple(f"code:{number}" for number in (*range(100), *(f"0{n}" for n in range(10))))

# Everything ``shape`` can put in place of a value.
TYPE_NAMES = frozenset(
    {"null", "bool", "int", "float", "unknown", "str:text"}
    | {UNRECOGNISED, *_CODES}
    | {_LIST, _ITEMS, _MISSING, _TOO_DEEP}
    | {name for name, _ in _FORMATS}
    | {
        name + minus + currency
        for name, _ in _NUMBERS
        for minus in ("", _MINUS_MARK)
        for currency in ("", _CURRENCY_MARK)
    }
)


def words(text: str) -> list[str]:
    """The words of a text in lower case and without diacritics, as written and as camelCase."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    found = []
    for run in re.findall(r"[^\W\d_]+", plain):
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", run)
        found += [run, *(parts if len(parts) > 1 else [])]
    return [word.casefold() for word in found]


def _is_private(word: str, private: frozenset[str]) -> bool:
    if word in _FIELD_WORDS:
        return False
    # Also inside a longer word, for names written together.
    return word in private or any(len(name) >= 4 and name in word for name in private)


@lru_cache(maxsize=4096)
def safe_key(key: str, private: frozenset[str] = frozenset()) -> str:
    """The key itself if it looks like a field name, otherwise a placeholder.

    ``private`` holds the words of all received values; a key with one of them is replaced
    unless the word is a common one for fields. Digits may only be a version, as in ``V4``.
    """
    if sum(character.isdigit() for character in key) >= 3:
        return ID_KEY
    if len(key) > _MAX_LABEL or not re.fullmatch(r"[A-Za-z_]+(?:[vV][0-9]{1,2})?", key):
        return OTHER_KEY
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", key)
    if any(_is_private(part.casefold(), private) for part in parts):
        return OTHER_KEY
    return key


def page_name(name: str) -> str:
    """A class or attribute name of a web page if it is made of known words, else ``<key>``."""
    if len(name) > _MAX_LABEL or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return OTHER_KEY
    numbers = 0
    for segment in re.split(r"[_-]+", name.strip("_-")):
        if re.fullmatch(r"[0-9]{1,2}", segment):
            numbers += 1
        elif segment.casefold() not in PAGE_WORDS:
            parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", segment)
            if "".join(parts) != segment or not all(p.casefold() in PAGE_WORDS for p in parts):
                return OTHER_KEY
    # One small number is a size, as in "col-md-6"; more could be a phone number.
    return name if numbers < 2 else OTHER_KEY


def is_status_text(value: Any) -> bool:
    """Whether this is a text made only of words that describe a status."""
    if not isinstance(value, str) or len(value) > _MAX_LABEL:
        return False
    if not all(character.isalpha() or character in " _-" for character in value):
        return False
    runs = re.split(r"[ _-]+", value.strip(" _-"))
    return all(
        run_words[0] in _STATUS_WORDS
        or (len(run_words) > 1 and all(word in _STATUS_WORDS for word in run_words[1:]))
        for run_words in map(words, runs)
        if run_words
    ) and any(map(words, runs))


def is_kept(key: str, value: Any, keep: frozenset[str] = STATUS_FIELDS) -> bool:
    """Whether this value may be shown: status words in a status field."""
    return key in keep and key in STATUS_FIELDS and is_status_text(value)


def _status(key: str, value: Any, codes: bool) -> str:
    """The value of a status field: its words, a small code, or a type name."""
    if is_status_text(value):
        return str(value)
    code = f"code:{value}"
    if codes and key not in _NOT_CODES and not isinstance(value, bool) and code in _CODES:
        return code
    kind = _leaf(value)
    return UNRECOGNISED if kind == "str:text" else kind


def _text_type(value: str) -> str:
    text = value.strip()
    for name, pattern in _FORMATS:
        if pattern.fullmatch(text):
            return name
    number = _CURRENCY.sub("", text)
    marks = _CURRENCY_MARK if number != text else ""
    if number.endswith("-"):
        number = number[:-1].rstrip()
        marks = _MINUS_MARK + marks
    for name, pattern in _NUMBERS:
        if pattern.fullmatch(number):
            return name + marks
    return "str:text"


def _leaf(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return _text_type(value)
    for kind, name in ((bool, "bool"), (int, "int"), (float, "float"), (Decimal, "float")):
        if isinstance(value, kind):
            return name
    return "unknown"


def _alternatives(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _merge_dicts(one: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    if _LIST in one:
        lengths = sorted({*_alternatives(one[_LIST]), *_alternatives(other[_LIST])})
        merged: dict[str, Any] = {_LIST: lengths if len(lengths) > 1 else lengths[0]}
        items = [part[_ITEMS] for part in (one, other) if _ITEMS in part]
        if items:
            merged[_ITEMS] = _merge(*items) if len(items) > 1 else items[0]
        return merged
    keys = [*one, *(key for key in other if key not in one)]
    return {key: _merge(one.get(key, _MISSING), other.get(key, _MISSING)) for key in keys}


def _merge(one: Any, other: Any) -> Any:
    """Combine two shapes. A JSON list in the result means "one of these"."""
    words: set[str] = set()
    # Objects and lists are kept apart; there is at most one of each.
    parts: dict[bool, dict[str, Any]] = {}
    for part in (*_alternatives(one), *_alternatives(other)):
        if isinstance(part, dict):
            kind = _LIST in part
            parts[kind] = _merge_dicts(parts[kind], part) if kind in parts else part
        else:
            words.add(part)
    result = [*sorted(words), *(parts[kind] for kind in sorted(parts))]
    return result if len(result) > 1 else result[0]


@dataclass(frozen=True, slots=True)
class _Rules:
    keep: frozenset[str]
    private: frozenset[str]
    codes: bool

    def part(self, key: str, value: Any, depth: int) -> Any:
        """The shape of the value under a key."""
        if key in self.keep and key in STATUS_FIELDS and not isinstance(value, dict | list | tuple):
            return _status(key, value, self.codes)
        return _shape(value, self, depth)


def _shape(value: Any, rules: _Rules, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return _TOO_DEEP
    if isinstance(value, list | tuple):
        result: dict[str, Any] = {_LIST: len(value)}
        for item in value:
            part = _shape(item, rules, depth + 1)
            result[_ITEMS] = _merge(result[_ITEMS], part) if _ITEMS in result else part
        return result
    if isinstance(value, dict):
        fields: dict[str, Any] = {}
        for raw_key, inner in value.items():
            key = safe_key(str(raw_key), rules.private)
            part = rules.part(key, inner, depth + 1)
            fields[key] = _merge(fields[key], part) if key in fields else part
        return fields
    return _leaf(value)


def shape(
    value: Any,
    *,
    keep: frozenset[str] = frozenset(),
    private: frozenset[str] = frozenset(),
    codes: bool = False,
) -> Any:
    """Replace every value with its type and format.

    Values of the fields in ``keep`` stay if the field is in ``STATUS_FIELDS`` and the value
    consists of known status words; with ``codes``, numbers from 0 to 99 stay there too. Field
    names with a word from ``private`` are replaced. A list becomes its length and the merged
    shape of its items; alternatives, including ``<missing>``, are shown as a JSON list.
    """
    return _shape(value, _Rules(keep, private, codes), 0)
