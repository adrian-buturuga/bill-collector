"""How often a password may be sent to a provider, by the owner or by a check.

Providers lock accounts after too many attempts, and each one may cost a text message, so
successful ones count as well. Kept in memory only: a restart forgets them.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

_DAY = timedelta(hours=24)
# How many in how long, and what the page says once that is reached.
_LIMITS = (
    (3, timedelta(minutes=15), "connect.limit_short"),
    (8, _DAY, "connect.limit_day"),
)
_MANY_FAILURES = 2


@dataclass(slots=True)
class _Attempt:
    at: datetime
    failed: bool = False


@dataclass(frozen=True, slots=True)
class Limit:
    """No further attempt before ``until``. ``text`` is the key of the reason."""

    text: str
    until: datetime


class Attempts:
    """The sign-ins of the last 24 hours by account."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Start with none."""
        self._clock = clock
        self._made: dict[str, list[_Attempt]] = {}

    def add(self, account_id: str) -> None:
        """Count a sign-in that is about to be sent."""
        self._made[account_id] = [*self._recent(account_id), _Attempt(self._clock())]

    def fail(self, account_id: str) -> None:
        """The latest one did not succeed."""
        if made := self._recent(account_id):
            made[-1].failed = True

    def succeed(self, account_id: str) -> None:
        """Earlier failures do not matter to the provider any more."""
        for attempt in self._recent(account_id):
            attempt.failed = False

    def limit(self, account_id: str) -> Limit | None:
        """What stands in the way of another one, if anything."""
        made, now = self._recent(account_id), self._clock()
        reached = [
            Limit(text, made[-most].at + period)
            for most, period, text in _LIMITS
            if len(made) >= most and now < made[-most].at + period
        ]
        return max(reached, key=lambda limit: limit.until, default=None)

    def is_risky(self, account_id: str) -> bool:
        """Whether so many failed that the provider may lock the account."""
        return sum(attempt.failed for attempt in self._recent(account_id)) >= _MANY_FAILURES

    def forget(self, account_id: str) -> None:
        """Drop what is known about a deleted account."""
        self._made.pop(account_id, None)

    def _recent(self, account_id: str) -> list[_Attempt]:
        now = self._clock()
        made = [a for a in self._made.get(account_id, []) if now - a.at < _DAY]
        for attempt in made:
            # Later than now if the clock was set back, and might then count for too long.
            attempt.at = min(attempt.at, now)
        if account_id in self._made:
            self._made[account_id] = made
        return made
