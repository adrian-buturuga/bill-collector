"""How often a password may be sent to a provider, by the owner or by a check.

Providers lock accounts after too many attempts, and each one may cost a text message, so
successful ones count as well. Kept in the database, so that a restart forgets none.

A clock may be wrong for a while, so the time of an attempt is never changed. While it is
later than the clock, the attempt counts from when it was first seen like that, and afterwards
from its own time again. So if the clock was up to a day ahead when a password was sent, the
wait can last up to 48 hours. A sign-in made with a clock more than a day ahead can cause a
second wait when real time reaches it, and a sign-in made then forgets that account's earlier
ones.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from bill_collector.storage.repo import LoginAttempt, Repo

_log = logging.getLogger(__name__)

_DAY = timedelta(hours=24)
# How many in how long, and what the page says once that is reached.
_LIMITS = (
    (3, timedelta(minutes=15), "connect.limit_short"),
    (8, _DAY, "connect.limit_day"),
)
_MANY_FAILURES = 2


class NotCountedError(RuntimeError):
    """The sign-in could not be written down, so its password must not be sent."""


@dataclass(frozen=True, slots=True)
class Limit:
    """No further attempt before ``until``. ``text`` is the key of the reason."""

    text: str
    until: datetime


class Attempts:
    """The sign-ins of the last 24 hours by account."""

    def __init__(self, clock: Callable[[], datetime], repo: Repo) -> None:
        """Go on from what ``repo`` holds."""
        self._clock = clock
        self._repo = repo

    def add(self, account_id: str) -> None:
        """Count a sign-in that is about to be sent.

        Raises :class:`NotCountedError` if that cannot be written down.
        """
        now = self._clock()
        try:
            self._repo.add_login_attempt(account_id, now, older_than=now - _DAY)
        except SQLAlchemyError as error:
            _log.error("could not count a sign-in, so nothing is sent", exc_info=error)
            raise NotCountedError from None

    def fail(self, account_id: str) -> None:
        """The latest one did not succeed."""
        self._note(lambda: self._repo.fail_last_login_attempt(account_id))

    def succeed(self, account_id: str) -> None:
        """Earlier failures do not matter to the provider any more."""
        self._note(lambda: self._repo.clear_login_failures(account_id))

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
        self._note(lambda: self._repo.delete_login_attempts(account_id))

    def _note(self, write: Callable[[], None]) -> None:
        # The attempt is counted already, and what the provider answered must not get lost.
        try:
            write()
        except SQLAlchemyError as error:
            _log.error("could not update the count of sign-ins", exc_info=error)

    def _recent(self, account_id: str) -> list[LoginAttempt]:
        """Those of the last day, each at the time it counts from, the earliest first."""
        now = self._clock()
        made = self._repo.list_login_attempts(account_id)
        if any(_note_is_wrong(a, now) for a in made):
            self._note(lambda: self._repo.see_login_attempts_ahead(now))
        counted = [replace(a, at=_counts_from(a, now)) for a in made]
        return sorted((a for a in counted if now - a.at < _DAY), key=lambda a: a.at)


def _note_is_wrong(attempt: LoginAttempt, now: datetime) -> bool:
    """Whether ``seen_ahead_at`` has to be written or cleared."""
    if attempt.at <= now:
        return attempt.seen_ahead_at is not None
    return attempt.seen_ahead_at is None or attempt.seen_ahead_at > now


def _counts_from(attempt: LoginAttempt, now: datetime) -> datetime:
    if attempt.at <= now:
        return attempt.at
    return min(attempt.seen_ahead_at or now, now)
