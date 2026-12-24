from typing import Any, Literal, cast

import pytest

from bill_collector.domain.money import Money


@pytest.mark.parametrize(
    "text,decimal,minor",
    [
        ("1.234,56", ",", 123456),
        ("1234,56", ",", 123456),
        ("1234.56", ".", 123456),
        ("1,234.56", ".", 123456),
        ("1.234.567,89", ",", 123456789),
        ("1.234", ",", 123400),
        ("89", ",", 8900),
        ("89,5", ",", 8950),
        ("0,05", ",", 5),
        ("-5,00", ",", -500),
        ("-0,50", ",", -50),
        ("0,00", ",", 0),
        ("  12,30\n", ",", 1230),
        ("\u00a012,30\u00a0", ",", 1230),
        ("\u202f12,30", ",", 1230),
    ],
)
def test_parse(text: str, decimal: Literal[",", "."], minor: int) -> None:
    assert Money.parse(text, "RON", decimal=decimal) == Money(minor, "RON")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",
        "1,234",  # three decimals
        "12.34",  # group of two
        "1.2345",
        "1234.567",  # first group too long
        "1..234",
        "0.123",  # not a grouping anyone writes
        "1,234.56",  # separators of the other convention
        "1 234,56",
        "1\u00a0234,56",
        "1_234",
        "12,",
        ",50",
        "+5",
        "- 5",
        "--5",
        "5-",
        "1e3",
        "12,30 RON",
        "\u0661\u0662",  # Arabic-Indic digits
        "\uff11\uff12",  # fullwidth digits
        "\u00b2",  # superscript two
    ],
)
def test_parse_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        Money.parse(text, "RON", decimal=",")


@pytest.mark.parametrize("currency", ["", "ron", "RO", "RONN", "R0N", "LEI\n", "ĂÎȘ"])
def test_currency_must_be_three_uppercase_letters(currency: str) -> None:
    with pytest.raises(ValueError):
        Money(1, currency)


@pytest.mark.parametrize("minor", [1.5, 100.0, True, "100"])
def test_minor_units_must_be_an_integer(minor: object) -> None:
    with pytest.raises(TypeError):
        Money(cast(Any, minor), "RON")


def test_unknown_decimal_separator_is_rejected() -> None:
    with pytest.raises(ValueError):
        Money.parse("1;5", "RON", decimal=cast(Any, ";"))
