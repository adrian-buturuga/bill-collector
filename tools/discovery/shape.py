"""Describe the structure of an answer without any of the data in it.

Everything is replaced unless a rule here says otherwise: a value becomes the name of its type
and format, and a key that could be data becomes ``<id>`` or ``<key>``.
"""

import re
from decimal import Decimal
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

ID_KEY = "<id>"
OTHER_KEY = "<key>"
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

# Everything ``shape`` can put in place of a value.
TYPE_NAMES = frozenset(
    {"null", "bool", "int", "float", "unknown", "str:text"}
    | {_LIST, _ITEMS, _MISSING, _TOO_DEEP}
    | {name for name, _ in _FORMATS}
    | {
        name + minus + currency
        for name, _ in _NUMBERS
        for minus in ("", _MINUS_MARK)
        for currency in ("", _CURRENCY_MARK)
    }
)


def safe_key(key: str) -> str:
    """The key itself if it looks like a field name, otherwise a placeholder."""
    if sum(character.isdigit() for character in key) >= 3:
        return ID_KEY
    if len(key) > _MAX_LABEL or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return OTHER_KEY
    return key


def is_kept(key: str, value: Any, keep: frozenset[str] = STATUS_FIELDS) -> bool:
    """Whether this value may be shown: a short plain word or phrase in a status field."""
    return (
        key in keep
        and key in STATUS_FIELDS
        and isinstance(value, str)
        and len(value) <= _MAX_LABEL
        and any(map(str.isalpha, value))
        and all(character.isalpha() or character in " _-" for character in value)
    )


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


def _shape(value: Any, keep: frozenset[str], depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return _TOO_DEEP
    if isinstance(value, list | tuple):
        result: dict[str, Any] = {_LIST: len(value)}
        for item in value:
            part = _shape(item, keep, depth + 1)
            result[_ITEMS] = _merge(result[_ITEMS], part) if _ITEMS in result else part
        return result
    if isinstance(value, dict):
        fields: dict[str, Any] = {}
        for raw_key, inner in value.items():
            key = safe_key(str(raw_key))
            part = inner if is_kept(key, inner, keep) else _shape(inner, keep, depth + 1)
            fields[key] = _merge(fields[key], part) if key in fields else part
        return fields
    return _leaf(value)


def shape(value: Any, *, keep: frozenset[str] = frozenset()) -> Any:
    """Replace every value with its type and format.

    Values of the fields in ``keep`` stay if the field is in ``STATUS_FIELDS`` and the value
    is a short plain word or phrase. A list becomes its length and the merged shape of its
    items; alternatives, including ``<missing>``, are shown as a JSON list.
    """
    return _shape(value, keep, 0)
