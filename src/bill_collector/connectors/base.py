"""The contract between the application and a provider connector.

Errors never carry response content, URLs or credentials: they have no message of their own
beyond a fixed key, and their ``__cause__`` and ``__context__`` are always ``None``.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum, auto
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

from bill_collector.domain.bills import LocationFacts
from bill_collector.logs import SafeLogger

type Credentials = dict[str, str]
type Reply = str
Session = dict[str, Any]

# The most characters an answer to a ``paste`` challenge may have.
LONGEST_PASTE = 16_000

_DETAIL_KEY = re.compile(r"[a-z][a-z0-9_.]{0,63}")


@dataclass(frozen=True, slots=True)
class Field:
    """One value the owner enters to connect an account."""

    name: str
    label_key: str
    secret: bool
    required: bool = True
    pattern: str | None = None


@dataclass(frozen=True, slots=True)
class Manifest:
    """What a connector is, which hosts it may reach and what it needs.

    ``unique_bill_ids`` says that the provider never gives two bills of an account the same ID,
    so that a bill named at another address is the same one, moved. ``unique_locations`` says that
    an account ID of the provider means the same thing in every account of the connector: each
    report names the one it was read for, no two accounts may have one, and an account keeps the
    one of its first stored check.

    A sign-in of a connector without ``fields`` starts with a question, and its ``login`` must
    make no request: it runs whenever the sign-in page is opened, with a client that refuses
    every request. Such a connector needs ``interactive_login``.

    Without ``keeps_credentials``, the secret fields are forgotten after the request that sends
    them and never stored; the connector keeps them out of :attr:`Challenge.state` and needs
    ``interactive_login``, because a check has nothing to sign in with.

    ``instructions_key`` names a text with one step a line, shown above the form; what stands
    between backticks is shown as a command to copy. Braces are written twice.
    """

    id: str
    name: str
    hosts: frozenset[str]
    fields: tuple[Field, ...]
    interactive_login: bool = False
    keep_alive: timedelta | None = None
    unique_bill_ids: bool = False
    keeps_credentials: bool = True
    instructions_key: str | None = None
    unique_locations: bool = False

    def __post_init__(self) -> None:
        """Refuse a connector that checks could not sign in by themselves, but would."""
        if not self.interactive_login and not (self.fields and self.keeps_credentials):
            raise ValueError("without fields or stored secrets, interactive_login is needed")


@dataclass(frozen=True, slots=True)
class Challenge:
    """A sign-in step that needs a person.

    ``sends_code`` must be set on a choice whose answer makes the provider send a code. It
    decides what counts as a further code, how soon one may be asked for, and which question
    "Send me another code" goes back to.

    A connector sets ``state["code_accepted"]`` once the provider has taken a code. If anything
    fails after that, the question is not asked again: the code cannot be used twice.
    """

    kind: Literal["choice", "code", "paste"]
    prompt_key: str
    options: tuple[tuple[str, str], ...] = ()
    state: dict[str, Any] = field(default_factory=dict, repr=False)
    sends_code: bool = False


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What a provider reports now. ``complete`` is false if anything could not be read.

    ``other_accounts`` are the provider's IDs of billing accounts that the login has and this
    sign-in does not read; ``None`` means that the provider did not tell. ``service`` is its ID
    of the one that was read, also when nothing was found there; a connector with
    ``unique_locations`` always gives it, and no location of another ID.
    """

    locations: tuple[LocationFacts, ...]
    complete: bool
    other_accounts: tuple[str, ...] | None = field(default=None, repr=False)
    service: str | None = field(default=None, repr=False)


class ErrorCategory(StrEnum):
    """Why a connector could not do its work."""

    INVALID_CREDENTIALS = auto()
    ACTION_REQUIRED = auto()
    RATE_LIMITED = auto()
    BLOCKED = auto()
    PROVIDER_UNAVAILABLE = auto()
    FORMAT_CHANGED = auto()
    LOGIN_LIMIT = auto()


class _Unchained(Exception):
    """An exception that cannot drag along the one it was raised from.

    An underlying error may quote a response, a URL or a password. ``raise ... from`` and
    implicit chaining still store it, but nothing that reads the attributes can see it.
    """

    @property
    def __cause__(self) -> None:
        return None

    @__cause__.setter
    def __cause__(self, value: BaseException | None) -> None:
        pass

    @property
    def __context__(self) -> None:
        return None

    @__context__.setter
    def __context__(self, value: BaseException | None) -> None:
        pass


class ConnectorError(_Unchained):
    """A failure with a fixed category and a translation key that describes it."""

    def __init__(self, category: ErrorCategory, detail_key: str) -> None:
        """``detail_key`` is a fixed key such as ``response_too_large``, never provider text."""
        if not _DETAIL_KEY.fullmatch(detail_key):
            raise ValueError("detail_key must be a short lowercase key")
        super().__init__(category, detail_key)
        self.category = category
        self.detail_key = detail_key

    def __str__(self) -> str:
        """Show the category and the key."""
        return f"{self.category}: {self.detail_key}"


class SessionExpired(_Unchained):
    """The session no longer works. An internal signal, never stored as a category."""

    def __init__(self) -> None:
        """Take no message, so that none can leak."""
        super().__init__()


@dataclass(slots=True)
class Context:
    """What a connector is given for one operation."""

    http: httpx.AsyncClient
    log: SafeLogger
    now: Callable[[], datetime]
    save_session: Callable[[Session], None]


class Connector(Protocol):
    """A provider connector.

    One with ``unique_locations`` should also be a :class:`NamesService`.

    Failures are raised as :class:`ConnectorError` or :class:`SessionExpired`. A connector
    calls ``ctx.save_session`` as soon as a provider replaces a token, before its next
    request. All requests go through ``ctx.http``.
    """

    manifest: Manifest

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        """Sign in, or say what a person has to do next."""
        ...

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge:
        """Continue a sign-in. A wrong reply raises and the challenge can be tried again."""
        ...

    async def refresh(self, ctx: Context, session: Session) -> Session:
        """Renew a session; raise :class:`SessionExpired` if that is not possible or supported."""
        ...

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        """Read the locations and bills.

        ``None`` means that the provider did not say; the application then keeps showing what
        it said before. If the provider does say that nothing is owed, report that as 0: a
        location with neither bills nor a balance counts as unknown.

        A location that could not be read in full must be left out of the snapshot, which is
        then not ``complete``. A balance shared by several contracts is reported on one location
        only, or it would be counted more than once.

        A connector must not retry by itself. A failure is raised, and the application decides
        whether and when to ask again.
        """
        ...


@runtime_checkable
class NamesService(Protocol):
    """A connector whose session says which service it is for.

    A sign-in for a service that the account may not have is then refused before anything is
    stored. Without it, only the first check finds out.
    """

    def service_of(self, session: Session) -> str | None:
        """The provider's ID of the billing account, without a request."""
        ...
