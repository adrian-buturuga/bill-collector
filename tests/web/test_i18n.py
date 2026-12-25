import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from string import Formatter

import pytest
from website import Site, open_site

import bill_collector.web
from bill_collector.connectors.base import ErrorCategory
from bill_collector.web.present import CATEGORIES
from bill_collector.web.translations import (
    LANGUAGES,
    Translator,
    load_texts,
    load_translators,
    preferred_language,
)

WEB = Path(bill_collector.web.__file__).parent
ENGLISH = load_texts("en")


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


def placeholders(text: str) -> list[set[str]]:
    """What each form of a text needs; one that depends on a number has several forms."""
    forms = text.split("|")
    return [{name for _, name, _, _ in Formatter().parse(form) if name} for form in forms]


def used_keys() -> set[str]:
    """Every key passed to ``t``, and every text that looks like a key of a known group."""
    groups = "|".join({key.partition(".")[0] for key in ENGLISH})
    pattern = re.compile(
        rf"""\bt\(\s*["']([^"']+)["']|["']((?:{groups})\.(?!html\b)[a-z_]+(?:\.[a-z_]+)*)["']"""
    )
    # Connectors name the texts of their own fields and questions.
    files = [*WEB.rglob("*.html"), *WEB.rglob("*.py"), *(WEB.parent / "connectors").glob("*.py")]
    files.append(WEB.parent / "attempts.py")
    found = [pattern.findall(path.read_text("utf-8")) for path in files]
    return {first or second for matches in found for first, second in matches}


@pytest.mark.parametrize("language", sorted(set(LANGUAGES) - {"en"}))
def test_languages_have_the_same_keys_and_placeholders(language: str) -> None:
    texts = load_texts(language)
    assert texts.keys() == ENGLISH.keys()
    for key, text in texts.items():
        assert text.strip(), key
        assert text.count("|") in (0, 2, 11), key
        if key.startswith("date."):
            assert text.count("|") == 11
            continue
        # One form for a single thing, and in every form the same values.
        assert all(form == placeholders(ENGLISH[key])[0] for form in placeholders(text)), key


def test_every_category_of_a_failed_check_has_a_text() -> None:
    assert set(CATEGORIES) == set(ErrorCategory)
    assert set(CATEGORIES.values()) <= ENGLISH.keys()


def test_every_key_exists_and_is_used() -> None:
    assert used_keys() == ENGLISH.keys()


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", {0: "0 bills", 1: "1 bill", 2: "2 bills", 19: "19 bills", 101: "101 bills"}),
        (
            "ro",
            {
                0: "0 facturi",
                1: "1 factură",
                2: "2 facturi",
                19: "19 facturi",
                20: "20 de facturi",
                100: "100 de facturi",
                101: "101 facturi",
                119: "119 facturi",
                120: "120 de facturi",
            },
        ),
    ],
)
def test_plurals(language: str, expected: dict[int, str]) -> None:
    forms = {
        "en": "{count} bill|{count} bills",
        "ro": "{count} factură|{count} facturi|{count} de facturi",
    }
    t = Translator(language, {"n": forms[language]}, {})
    assert {number: t.count("n", number) for number in expected} == expected


@pytest.mark.parametrize(
    ("minor", "english", "romanian"),
    [
        (123456, "1,234.56 RON", "1.234,56 RON"),
        (5, "0.05 RON", "0,05 RON"),
        (-123456, "-1,234.56 RON", "-1.234,56 RON"),
        (100000000, "1,000,000.00 RON", "1.000.000,00 RON"),
    ],
)
def test_amounts_follow_the_language(minor: int, english: str, romanian: str) -> None:
    translators = load_translators()
    assert translators["en"].amount(minor, "RON") == english
    assert translators["ro"].amount(minor, "RON") == romanian


def test_dates_follow_the_language_and_moments_are_in_bucharest() -> None:
    translators = load_translators()
    day = date(2026, 5, 3)
    assert translators["en"].day(day) == "3 May 2026"
    assert translators["ro"].day(day) == "3 mai 2026"
    # Still 2026 in UTC.
    moment = datetime(2026, 12, 31, 22, 5, tzinfo=UTC)
    assert translators["en"].moment(moment) == "1 Jan 2027, 00:05"
    assert translators["ro"].moment(moment) == "1 ian. 2027, 00:05"
    assert translators["en"].month(date(2026, 12, 1)) == "December"
    assert translators["ro"].month(date(2026, 12, 1)) == "decembrie"


def test_every_file_is_offered() -> None:
    assert {path.stem for path in (WEB / "i18n").glob("*.json")} == set(LANGUAGES)


def test_a_missing_text_is_shown_in_english() -> None:
    t = Translator("ro", {"a": "unu {n}"}, {"a": "one {n}", "b": "two {n}"})
    assert (t("a", n=1), t("b", n=2)) == ("unu 1", "two 2")


@pytest.mark.parametrize(
    ("header", "language"),
    [
        ("", "en"),
        ("ro", "ro"),
        ("ro-RO,ro;q=0.9,en;q=0.8", "ro"),
        ("en-GB,ro;q=0.9", "en"),
        ("de, RO;q=0.3", "ro"),
        ("en;q=0.2, ro; q=0.7", "ro"),
        ("ro;q=0", "en"),
        ("ro;q=nan", "en"),
        ("*", "en"),
        (";;,,=", "en"),
    ],
)
def test_the_browser_preference_is_followed(header: str, language: str) -> None:
    assert preferred_language(header) == language


def test_the_page_says_which_language_it_is_in(site: Site) -> None:
    page = site.browser().get("/signin", headers={"accept-language": "ro"})
    assert '<html lang="ro">' in page.text and "Parolă" in page.text
    page = site.browser().get("/signin", headers={"accept-language": "de"})
    assert '<html lang="en">' in page.text


def test_a_choice_is_remembered_and_beats_the_browser(site: Site) -> None:
    browser = site.browser()
    page = browser.get("/signin?next=%2Fbills&lang=ro", headers={"accept-language": "en"})
    assert '<html lang="ro">' in page.text
    # The link to the other language keeps the rest of the address.
    assert 'href="?next=%2Fbills&amp;lang=en"' in page.text
    later = browser.get("/nothing", headers={"accept-language": "en"})
    assert '<html lang="ro">' in later.text


@pytest.mark.parametrize("value", ["de", "../en", "<b>", ""])
def test_an_unknown_choice_is_ignored(site: Site, value: str) -> None:
    browser = site.browser()
    page = browser.get("/signin", params={"lang": value}, headers={"accept-language": "ro"})
    assert '<html lang="ro">' in page.text and browser.cookie("language") is None
    browser.client.cookies.set("bill_collector_language", value)
    assert '<html lang="en">' in browser.get("/signin").text


def test_romanian_requests_are_grammatical() -> None:
    texts = load_texts("ro")
    for key, text in texts.items():
        assert not re.search(r"[Vv]ă rugăm (?!să )", text), key
        # A household and an account cannot be suspended, only the checks can stop.
        assert "suspendat" not in text, key
