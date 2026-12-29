"""What the connectors to real providers read the same way."""

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation

import httpx

from bill_collector.connectors.base import ConnectorError, ErrorCategory, Session, SessionExpired
from bill_collector.connectors.http import is_html, is_markup
from bill_collector.domain.money import Money

# Far beyond any household bill, and far within what the database holds.
_MOST_MINOR = 1_000_000_000 * 100
_BAN = Decimal("0.01")


def format_changed(detail_key: str = "missing_fields") -> ConnectorError:
    """The provider answered in a way that cannot be read."""
    return ConnectorError(ErrorCategory.FORMAT_CHANGED, detail_key)


def believable(money: Money) -> Money:
    """An amount of a reply, unless it is beyond any bill in either direction."""
    if abs(money.minor) > _MOST_MINOR:
        raise format_changed("bad_response")
    return money


def bani(value: Decimal, currency: str) -> Money:
    """A fraction of an answer that is a whole number of bani."""
    try:
        rounded = value.quantize(_BAN)
    except InvalidOperation:  # too large to hold its bani
        raise format_changed() from None
    if rounded != value:
        raise format_changed()
    return Money(int(rounded.scaleb(2)), currency)


def rejected() -> ConnectorError:
    """The provider did not take the email address and password."""
    return ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "rejected")


def check_refusal(response: httpx.Response, refusal: Exception) -> None:
    """Raise ``refusal`` for a 401 or 403 of the service itself, and reject a redirect."""
    if response.status_code in (401, 403):
        # A web page is more likely a gateway's than an opinion about the password or session.
        if is_html(response):
            raise ConnectorError(ErrorCategory.BLOCKED, "http_status")
        raise refusal
    if response.has_redirect_location:
        raise format_changed("bad_response")


def check_sign_in_error(response: httpx.Response, detail_key: str) -> None:
    """Stop if a sign-in was answered with 500 and words, which may be a refused password.

    Such a password must not be sent again by itself. An empty body or a web page is an outage.
    """
    if response.status_code == 500 and response.content.strip() and not is_markup(response):
        raise ConnectorError(ErrorCategory.ACTION_REQUIRED, detail_key)


def unexpired(now: datetime, session: Session, *names: str) -> tuple[str, ...]:
    """These values of a stored session that is still good; nothing is sent to find out."""
    try:
        expired = now >= datetime.fromisoformat(session["expires_at"])
        values = tuple(session[name] for name in names)
    except (KeyError, TypeError, ValueError):
        raise SessionExpired from None
    if expired:
        raise SessionExpired
    return values


def lowest(ids: Iterable[str]) -> str | None:
    """The lowest ID; shorter first, so that numbers are compared as numbers."""
    return min(ids, key=lambda key: (len(key), key), default=None)
