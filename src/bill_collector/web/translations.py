"""Interface text in English and Romanian."""

import json
import re
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

LANGUAGES = {"en": "English", "ro": "Română"}
DEFAULT = "en"

_FOLDER = Path(__file__).parent / "i18n"
_BUCHAREST = ZoneInfo("Europe/Bucharest")
_SWAPPED = str.maketrans(",.", ".,")
_QUALITY = re.compile(r"q=(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)")


def load_texts(language: str) -> dict[str, str]:
    """The texts of one language by key."""
    texts: dict[str, str] = json.loads((_FOLDER / f"{language}.json").read_text("utf-8"))
    return texts


class Translator:
    """Looks up texts in one language."""

    def __init__(self, language: str, texts: Mapping[str, str], fallback: Mapping[str, str]):
        """``fallback`` holds the English texts, shown where ``texts`` has none."""
        self.language = language
        self._texts = texts
        self._fallback = fallback

    def _text(self, key: str) -> str:
        return self._texts.get(key) or self._fallback[key]

    def __call__(self, key: str, **values: object) -> str:
        """The text for a key with its placeholders filled in; plain text, not HTML."""
        return self._text(key).format(**values)

    def count(self, key: str, count: int) -> str:
        """The form of a text that fits the number; the forms are separated by ``|``.

        English has one for 1 and one for the rest. Romanian also says "20 de facturi", for
        numbers whose last two digits are 00 or 20 to 99.
        """
        forms = self._text(key).split("|")
        if count == 1:
            form = 0
        elif self.language == "ro" and count and not 1 <= count % 100 <= 19:
            form = 2
        else:
            form = 1
        return forms[min(form, len(forms) - 1)].format(count=count)

    def amount(self, minor: int, currency: str) -> str:
        """An amount with the separators of the language, such as ``1.234,56 RON``."""
        units, cents = divmod(abs(minor), 100)
        text = f"{units:,}.{cents:02}"
        if self.language == "ro":
            text = text.translate(_SWAPPED)
        return f"{'-' if minor < 0 else ''}{text} {currency}"

    def month(self, day: date) -> str:
        """The name of the month, as inside a sentence."""
        return self._text("date.months").split("|")[day.month - 1]

    def day(self, day: date) -> str:
        """A date such as ``3 May 2026``."""
        return f"{day.day} {self._text('date.short_months').split('|')[day.month - 1]} {day.year}"

    def moment(self, moment: datetime) -> str:
        """A date and time in Romania."""
        local = moment.astimezone(_BUCHAREST)
        return f"{self.day(local.date())}, {local:%H:%M}"


def load_translators() -> dict[str, Translator]:
    """A translator for each language."""
    english = load_texts(DEFAULT)
    return {name: Translator(name, load_texts(name), english) for name in LANGUAGES}


def _quality(parameters: str) -> float:
    match = _QUALITY.fullmatch(parameters.replace(" ", ""))
    return float(match[1]) if match else 0.0


def preferred_language(accept_language: str) -> str:
    """The language a browser prefers among ours, English if it accepts none."""
    best, best_quality = DEFAULT, 0.0
    for item in accept_language.split(","):
        tag, _, parameters = item.partition(";")
        language = tag.strip().lower().partition("-")[0]
        quality = _quality(parameters) if parameters else 1.0
        if language in LANGUAGES and quality > best_quality:
            best, best_quality = language, quality
    return best
