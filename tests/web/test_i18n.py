import re
from collections.abc import Iterator
from pathlib import Path
from string import Formatter

import pytest
from website import Site, open_site

import bill_collector.web
from bill_collector.web.translations import (
    LANGUAGES,
    Translator,
    load_texts,
    preferred_language,
)

WEB = Path(bill_collector.web.__file__).parent
ENGLISH = load_texts("en")


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


def placeholders(text: str) -> list[str]:
    return sorted(name for _, name, _, _ in Formatter().parse(text) if name is not None)


def used_keys() -> set[str]:
    """Every key passed to ``t``, and every text that looks like a key of a known group."""
    groups = "|".join({key.partition(".")[0] for key in ENGLISH})
    pattern = re.compile(rf"""\bt\(\s*["']([^"']+)["']|["']((?:{groups})\.(?!html\b)[a-z_]+)["']""")
    files = [*WEB.rglob("*.html"), *WEB.rglob("*.py")]
    found = [pattern.findall(path.read_text("utf-8")) for path in files]
    return {first or second for matches in found for first, second in matches}


@pytest.mark.parametrize("language", sorted(set(LANGUAGES) - {"en"}))
def test_languages_have_the_same_keys_and_placeholders(language: str) -> None:
    texts = load_texts(language)
    assert texts.keys() == ENGLISH.keys()
    for key, text in texts.items():
        assert text.strip(), key
        assert placeholders(text) == placeholders(ENGLISH[key]), key


def test_every_key_exists_and_is_used() -> None:
    assert used_keys() == ENGLISH.keys()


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
