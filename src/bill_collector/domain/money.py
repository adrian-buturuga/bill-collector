"""Money as integer minor units of one currency."""

import re
from dataclasses import dataclass
from typing import Literal

_CURRENCY = re.compile("[A-Z]{3}")

# One pattern per decimal separator; the other one groups thousands.
_AMOUNTS = {
    decimal: re.compile(
        rf"(?P<sign>-?)"
        rf"(?P<units>[1-9][0-9]{{0,2}}(?:{re.escape(group)}[0-9]{{3}})+|[0-9]+)"
        rf"(?:{re.escape(decimal)}(?P<cents>[0-9]{{1,2}}))?"
    )
    for decimal, group in ((",", "."), (".", ","))
}


@dataclass(frozen=True, slots=True)
class Money:
    """An amount in minor units (1/100) of a currency."""

    minor: int
    currency: str

    def __post_init__(self) -> None:
        """Refuse floats and anything that is not a three-letter currency code."""
        if type(self.minor) is not int:
            raise TypeError("minor units must be an integer")
        if not _CURRENCY.fullmatch(self.currency):
            raise ValueError("currency must be three uppercase letters")

    @classmethod
    def parse(cls, text: str, currency: str, *, decimal: Literal[",", "."]) -> "Money":
        """Read an amount written with the given decimal separator.

        Anything ambiguous raises ``ValueError``. The text is left out of the message
        so that it cannot end up in a log.
        """
        pattern = _AMOUNTS.get(decimal)
        match = pattern.fullmatch(text.strip()) if pattern else None
        if match is None:
            raise ValueError("not a valid amount")
        units = int(match["units"].replace(",", "").replace(".", ""))
        minor = units * 100 + int((match["cents"] or "").ljust(2, "0"))
        return cls(-minor if match["sign"] else minor, currency)
