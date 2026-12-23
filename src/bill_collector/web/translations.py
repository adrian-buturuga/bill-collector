"""Interface text in English and Romanian."""

import json
import re
from collections.abc import Mapping
from pathlib import Path

LANGUAGES = {"en": "English", "ro": "Română"}
DEFAULT = "en"

_FOLDER = Path(__file__).parent / "i18n"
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

    def __call__(self, key: str, **values: object) -> str:
        """The text for a key with its placeholders filled in; plain text, not HTML."""
        text = self._texts.get(key) or self._fallback[key]
        return text.format(**values)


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
