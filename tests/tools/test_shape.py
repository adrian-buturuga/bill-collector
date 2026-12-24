import json
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from shape import STATUS_FIELDS, TYPE_NAMES, safe_key, shape, words

STATUS = frozenset({"status"})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "null"),
        (True, "bool"),
        (12345, "int"),
        (12.5, "float"),
        (Decimal("12.5"), "float"),
        ("", "str:empty"),
        ("true", "str:bool"),
        ("31.12.2025", "str:date(dd.mm.yyyy)"),
        ("31/12/2025", "str:date(dd/mm/yyyy)"),
        ("2025-12-31", "str:date(yyyy-mm-dd)"),
        ("20251231", "str:date(yyyymmdd)"),
        ("2025-12-31T10:00:00Z", "str:datetime(yyyy-mm-ddThh:mm)"),
        ("123,45", "str:decimal(,)"),
        ("-123.45", "str:decimal(.)"),
        ("1.234,56", "str:decimal(.,)"),
        ("1,234.56", "str:decimal(,.)"),
        ("1.234,56 lei", "str:decimal(.,)+currency"),
        ("123,45-", "str:decimal(,)+trailing-minus"),
        ("5001234567", "str:digits"),
        ("Ștefănescu Ioana", "str:text"),
        ("RO49AAAA1B31007593840000", "str:text"),
        (b"Ioana", "unknown"),
        (object(), "unknown"),
    ],
)
def test_leaves_become_type_names(value: Any, expected: str) -> None:
    assert shape(value) == expected
    assert expected in TYPE_NAMES


def test_keys_and_list_lengths_stay_but_values_do_not() -> None:
    answer = {
        "name": "Ștefănescu Ioana",
        "address": {"street": "Strada Lalelelor 7"},
        "access_token": "eyJabc.def",
        "bills": [{"amount": "123,45", "id": "900123"}, {"amount": "1.234,56", "id": "900124"}],
    }
    result = shape(answer)
    assert result == {
        "name": "str:text",
        "address": {"street": "str:text"},
        "access_token": "str:text",
        "bills": {
            "<list>": 2,
            "<items>": {"amount": ["str:decimal(,)", "str:decimal(.,)"], "id": "str:digits"},
        },
    }


def test_optional_fields_stay_visible() -> None:
    rows = [{"a": 1}, {"a": 1, "due": "31.12.2025"}, {"a": None}]
    assert shape(rows)["<items>"] == {
        "a": ["int", "null"],
        "due": ["<missing>", "str:date(dd.mm.yyyy)"],
    }


def test_nested_lists_and_mixed_items() -> None:
    assert shape([]) == {"<list>": 0}
    rows = [{"docs": [1]}, {"docs": [1, 2, 3]}, {"docs": []}, "x"]
    assert shape(rows) == {
        "<list>": 4,
        "<items>": ["str:text", {"docs": {"<list>": [0, 1, 3], "<items>": "int"}}],
    }


@pytest.mark.parametrize(
    "value",
    ["Neachitată", "NEACHITATA", "PARTIALLY_PAID", "in curs de plată", "not-paid", "NotPaid"],
)
def test_status_words_are_kept_only_when_asked(value: str) -> None:
    assert shape({"status": value}, keep=STATUS) == {"status": value}
    assert shape({"status": value}) == {"status": "str:text"}


@pytest.mark.parametrize(
    "value",
    [
        "Ștefănescu",
        "Client Ștefănescu",
        "neachitata Ioana",
        "paid " * 9,
        "cod 123",
        "unpaid 1",
        "ion@example.com",
        "Str. Lalelelor",
        " - ",
    ],
)
def test_other_texts_in_a_status_are_replaced(value: str) -> None:
    assert shape({"status": value}, keep=STATUS) == {"status": "str:unrecognised-status"}


def test_known_formats_in_a_status_are_still_named() -> None:
    answer = [{"status": v} for v in ("", "12,50", "31.12.2025", "true", "500123")]
    assert set(shape(answer, keep=STATUS)["<items>"]["status"]) == {
        "str:empty",
        "str:decimal(,)",
        "str:date(dd.mm.yyyy)",
        "str:bool",
        "str:digits",
    }


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("status", 0, "code:0"),
        ("status", 99, "code:99"),
        ("status", "05", "code:05"),
        ("status", 100, "int"),
        ("status", -1, "int"),
        ("status", "100", "str:digits"),
        ("status", True, "bool"),
        ("paid", 45, "int"),  # may be an amount
        ("amount", 5, "int"),
    ],
)
def test_status_codes(field: str, value: Any, expected: str) -> None:
    keep = frozenset({"status", "paid", "amount"})
    assert shape({field: value}, keep=keep, codes=True) == {field: expected}
    assert not str(shape({field: value}, keep=keep)[field]).startswith("code:")


def test_only_status_fields_can_be_kept() -> None:
    answer = {"name": "Ioana", "state": "Ilfov", "city": "Cluj"}
    assert shape(answer, keep=frozenset(answer)) == dict.fromkeys(answer, "str:text")
    assert not {"name", "state", "city", "address"} & STATUS_FIELDS


def test_keeping_does_not_reach_into_nested_values() -> None:
    answer = {"status": {"name": "Ioana"}, "stare": ["Ioana"]}
    result = shape(answer, keep=frozenset({"status", "stare"}))
    assert "Ioana" not in json.dumps(result)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("invoice_number", "invoice_number"),
        ("InvoicesListV4", "InvoicesListV4"),
        ("5001234567", "<id>"),
        ("contract_123", "<id>"),
        ("a1b2c3", "<id>"),
        ("Bloc12", "<key>"),
        ("B12ABC", "<key>"),
        ("Bloc_7", "<key>"),
        ("a_v2", "a_v2"),
        ("ion@example.com", "<key>"),
        ("Ștefănescu", "<key>"),
        ("Strada Lalelelor", "<key>"),
        ("ion.popescu", "<key>"),
        ("a" * 41, "<key>"),
        ("", "<key>"),
    ],
)
def test_keys_that_could_be_data(key: str, expected: str) -> None:
    assert safe_key(key) == expected
    assert shape({key: 1}) == {expected: "int"}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Ioana_Stefanescu", "<key>"),
        ("contactIoana", "<key>"),
        ("IOANAStefan", "<key>"),
        ("stefanescuioana", "<key>"),
        ("electricitate", "electricitate"),
        ("invoice_number", "invoice_number"),
        ("numarFactura", "numarFactura"),
        ("something_else", "something_else"),
    ],
)
def test_field_names_with_a_received_word(key: str, expected: str) -> None:
    private = frozenset({"ioana", "stefanescu", "electricitate", "invoice", "factura"})
    assert safe_key(key, private) == expected
    assert shape({key: 1}, private=private) == {expected: "int"}


def test_words_ignore_case_and_diacritics() -> None:
    assert set(words("Ștefănescu-ȚĂRANU, IoanaMaria 7B")) == {
        *("stefanescu", "taranu", "ioanamaria", "ioana", "maria", "b"),
    }


def test_replaced_keys_are_merged() -> None:
    assert shape({"100200": {"a": 1}, "100201": {"a": "x"}}) == {"<id>": {"a": ["int", "str:text"]}}


def test_very_deep_answers_are_cut_off() -> None:
    value: Any = "Ioana"
    for _ in range(5000):
        value = {"a": value}
    assert "Ioana" not in json.dumps(shape(value))


_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda inner: st.lists(inner) | st.dictionaries(st.text(), inner),
    max_leaves=20,
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (k, *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


@given(st.dictionaries(st.text(), _json))
def test_nothing_but_type_names_and_safe_keys_comes_out(answer: dict[str, Any]) -> None:
    keys: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            keys.update(map(safe_key, value))
            for inner in value.values():
                collect(inner)
        elif isinstance(value, list):
            for inner in value:
                collect(inner)

    collect(answer)
    assert set(_strings(shape(answer))) <= TYPE_NAMES | keys
