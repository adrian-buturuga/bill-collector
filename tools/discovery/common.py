"""What the discovery scripts share: asking, calling, redacting and writing the result."""

import asyncio
import getpass
import json
import re
import signal
import traceback
import warnings
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from shape import (
    ID_KEY,
    OTHER_KEY,
    PAGE_TAGS,
    PAGE_WORDS,
    STATUS_FIELDS,
    TYPE_NAMES,
    is_kept,
    is_status_text,
    page_name,
    safe_key,
    shape,
    words,
)

from bill_collector.connectors.base import ConnectorError
from bill_collector.connectors.http import restricted_client
from bill_collector.connectors.pages import Element

MAX_LOCATIONS = 5
MAX_REQUESTS = 40
PAUSE_SECONDS = 1.0
OUTPUT = Path(__file__).resolve().parents[2] / "discovery-output"
TIME_ZONE = ZoneInfo("Europe/Bucharest")

type Pause = Callable[[float], Awaitable[None]]


class Outcome(StrEnum):
    """How a request, or the whole run, ended."""

    OK = "ok"
    LOGIN_REFUSED = "login refused"
    BOT_PROTECTION = "bot protection"
    WEB_PAGE = "web page instead of data"
    REFUSED = "refused"
    TOO_MANY = "too many requests"
    HTTP_ERROR = "http error"
    PROVIDER_ERROR = "provider reported an error"
    NOT_UNDERSTOOD = "answer not understood"
    NETWORK = "network error"
    LIMIT = "request limit reached"
    CODE_REFUSED = "code refused"
    NO_CODE = "stopped by you before the code was used"


_EXPLANATIONS = {
    Outcome.LOGIN_REFUSED: (
        "The provider refused the login. Before running this again, check the email and\n"
        "password on the provider's own site or app, so the account does not get locked."
    ),
    Outcome.BOT_PROTECTION: (
        "The provider's bot protection answered instead of the service. The script does not\n"
        "try to get around it."
    ),
    Outcome.WEB_PAGE: "The provider answered with a web page instead of data.",
    Outcome.REFUSED: "The provider no longer accepted the session.",
    Outcome.TOO_MANY: "The provider said there were too many requests. Wait before trying again.",
    Outcome.HTTP_ERROR: "The provider answered with an error or a redirect.",
    Outcome.PROVIDER_ERROR: "The provider reported an error.",
    Outcome.NOT_UNDERSTOOD: "The provider's answer was not in a format the script understands.",
    Outcome.NETWORK: "The provider could not be reached. Check the internet connection.",
    Outcome.LIMIT: f"The limit of {MAX_REQUESTS} requests was reached.",
    Outcome.CODE_REFUSED: "The provider did not accept the code. It was not tried again.",
    Outcome.NO_CODE: "Nothing more was asked of the provider.",
}


class StoppedError(Exception):
    """The run cannot continue."""

    def __init__(self, outcome: Outcome) -> None:
        """Remember why."""
        super().__init__(outcome.value)
        self.outcome = outcome


class UnreadableError(Exception):
    """The answer is not in the expected format."""


type Reader = Callable[[bytes], tuple[Any, bool]]
"""Turns a body into data, and says whether the data is an error message."""

type OwnPage = Callable[[str], bool]
"""Whether a body, in lower case, is a page that the provider itself is expected to answer."""

type Recognised = Callable[[Element], bool]
"""Whether a parsed page has the content that this step expects."""


@dataclass(frozen=True, slots=True)
class Redirect:
    """Where the provider sends the script next."""

    url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Provider[F]:
    """One provider's part of a run."""

    id: str
    name: str
    hosts: frozenset[str]
    operations: tuple[str, ...]
    facts: tuple[type[Any], ...]
    collect: "Callable[[Recorder], Awaitable[F]]"
    words: tuple[str, ...] = ()
    status_codes: bool = False
    # What is asked of the owner, if not an email and a password; ``None`` sends nothing.
    ask: Callable[[], dict[str, str] | None] | None = None
    # What the script says about itself, if not that it signs in once and reads.
    intro: str = ""
    explanations: Mapping[Outcome, str] = field(default_factory=dict)
    # Whether the result may hold tag, class and attribute names of web pages.
    pages: bool = False
    # What goes on after the result has been written.
    afterwards: "Callable[[Recorder], Awaitable[None]] | None" = None


def dicts(value: Any) -> Iterator[dict[str, Any]]:
    """Every object in an answer, at any depth, outermost first."""
    waiting = deque([value])
    while waiting:
        current = waiting.popleft()
        if isinstance(current, dict):
            yield current
            waiting.extend(current.values())
        elif isinstance(current, list):
            waiting.extend(current)


def leaves(value: Any) -> Iterator[tuple[str, Any]]:
    """Every single value in an answer with the key it was under."""
    waiting = [("", value)]
    while waiting:
        key, current = waiting.pop()
        if isinstance(current, dict):
            waiting.extend((str(name), inner) for name, inner in current.items())
        elif isinstance(current, list):
            # An item is not directly under the key, so it is never a kept value.
            waiting.extend(("", inner) for inner in current)
        else:
            yield key, current


def text_of(value: Any) -> str:
    """A text or number as text; anything else is empty."""
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        return ""
    return str(value).strip()


def amount(value: Any) -> Decimal | None:
    """An amount in either notation, or ``None`` if it is not clearly one."""
    text = re.sub(r"\s*(?:lei|ron)$", "", text_of(value), flags=re.IGNORECASE)
    text = re.sub(r"\s", "", text)
    if text.endswith("-"):
        text = "-" + text[:-1]
    if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+,\d+", text, re.ASCII):
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(?:,\d{3})+\.\d+", text, re.ASCII):
        text = text.replace(",", "")
    elif re.fullmatch(r"-?\d{1,3}[.,]\d{3}", text, re.ASCII) and isinstance(value, str):
        return None  # 1.147 may be a thousand or a fraction
    text = text.replace(",", ".")
    return Decimal(text) if re.fullmatch(r"-?\d+(?:\.\d+)?", text, re.ASCII) else None


def cookie_name(name: str, private: frozenset[str]) -> str:
    """The name of a cookie without its numbers, or a placeholder if it could be data."""
    if digit := re.search(r"\d", name):
        name = name[: digit.start()].rstrip("_-")
        if len(name) < 3:
            return ID_KEY
    return safe_key(name.replace("-", "_"), private - PAGE_WORDS)


def prompt(text: str) -> str:
    """Ask during a run; Ctrl+C stops at once, also while waiting for the answer."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return input(text).strip()
    finally:
        signal.signal(signal.SIGINT, previous)


# A comment ends at its first "-->" and nothing is tried twice, so a hostile page costs no time.
_HTML = re.compile(
    r"(?:\s|<\?xml[^>]*>|<!--(?:(?!-->).)*-->)*+<(?:!doctype\s+html|html)\b", re.DOTALL
)


# Imperva and Cloudflare: these stop the run also on a page that is expected.
_PROTECTION = ("incapsula", "imperva", '"incidentid"', "cf-chl", "cf_chl")


def _text(response: httpx.Response) -> str:
    return response.content.decode("utf-8", errors="replace").removeprefix("\ufeff").casefold()


def _expected(body: str, own_page: OwnPage) -> Outcome | None:
    """What stands against a body where the provider's own page is expected."""
    if any(mark in body for mark in _PROTECTION):
        return Outcome.BOT_PROTECTION
    start = body.lstrip()
    if not start or start.startswith(("{", "[")) or own_page(body):
        return None
    return Outcome.BOT_PROTECTION if "captcha" in body else Outcome.WEB_PAGE


def _page(response: httpx.Response, readable: bool) -> Outcome | None:
    """Recognise a page by its content; some services label their data as one."""
    body = _text(response)
    labelled = "text/html" in response.headers.get("content-type", "").lower()
    is_html = _HTML.match(body) is not None or (labelled and not readable and bool(body.strip()))
    # Imperva can also refuse with a small JSON answer. Data may well mention a captcha.
    marks = ("incapsula", "imperva", '"incidentid"')
    if any(mark in body for mark in (*marks, *(("captcha", "cf-chl") if is_html else ()))):
        return Outcome.BOT_PROTECTION
    return Outcome.WEB_PAGE if is_html else None


def _redirect(response: httpx.Response) -> tuple[Outcome, Any]:
    """Only a redirect that drops the body is followed, so nothing entered is sent again."""
    if any(mark in _text(response) for mark in _PROTECTION):
        return Outcome.BOT_PROTECTION, None
    try:
        url = response.request.url.join(response.headers["location"])
    except (httpx.InvalidURL, UnicodeError):
        return Outcome.NOT_UNDERSTOOD, None
    return Outcome.OK, Redirect(str(url))


def _classify(
    response: httpx.Response,
    reader: Reader,
    own_page: OwnPage | None,
    recognised: Recognised | None,
) -> tuple[Outcome, Any]:
    status = response.status_code
    if own_page and status in (301, 302, 303) and response.has_redirect_location:
        return _redirect(response)
    readable, payload, reported = True, None, False
    try:
        payload, reported = reader(response.content)
    except UnreadableError:
        readable = False
    if own_page is None:
        page = _page(response, readable)
    elif recognised and isinstance(payload, Element) and recognised(payload):
        page = None  # the provider's own page, whatever else it carries
    else:
        page = _expected(_text(response), own_page)
    if page is not None:
        return page, None
    outcome = Outcome.OK if readable else Outcome.NOT_UNDERSTOOD
    if status == 429:
        outcome = Outcome.TOO_MANY
    elif status in (401, 403):
        outcome = Outcome.REFUSED
    elif reported and status <= 500:  # SOAP sends its errors with 500
        outcome = Outcome.PROVIDER_ERROR
    elif not 200 <= status < 300:
        outcome = Outcome.HTTP_ERROR
    return outcome, payload


# After any of these, more requests would be pointless or unwelcome.
_ALWAYS_STOP = frozenset({Outcome.BOT_PROTECTION, Outcome.WEB_PAGE, Outcome.TOO_MANY})


@dataclass(slots=True)
class Recorder:
    """Makes the requests, one at a time, and remembers what the result must not contain."""

    client: httpx.AsyncClient = field(repr=False)
    entered: dict[str, str] = field(repr=False)
    pause: Pause
    cookie_names: set[str] = field(default_factory=set, repr=False)
    # Whether a recognised page carried a mark of Imperva or Cloudflare.
    marked: bool = False
    secrets: set[str] = field(default_factory=set, repr=False)
    received: set[str] = field(default_factory=set, repr=False)
    numbers: set[str] = field(default_factory=set, repr=False)
    keys: set[str] = field(default_factory=set, repr=False)
    answers: dict[str, list[Any]] = field(default_factory=dict, repr=False)
    calls: list[dict[str, Any]] = field(default_factory=list, repr=False)
    ended: Outcome = Outcome.OK

    def __post_init__(self) -> None:
        """Protect the credentials from the start."""
        self.secrets.update(self.entered.values())
        self.received.update(words(self.email))

    @property
    def email(self) -> str:
        """The email that was entered, if one was asked for."""
        return self.entered.get("email", "")

    @property
    def password(self) -> str:
        """The password that was entered, if one was asked for."""
        return self.entered.get("password", "")

    @property
    def complete(self) -> bool:
        """Whether every request so far succeeded."""
        worked = all(call["outcome"] == Outcome.OK for call in self.calls)
        return worked and self.ended is Outcome.OK

    @property
    def private(self) -> frozenset[str]:
        """The words of everything received and of the email, except status texts."""
        return frozenset(self.received)

    async def call(
        self,
        operation: str,
        method: str,
        url: str,
        *,
        reader: Reader,
        login: bool = False,
        may_refuse: bool = False,
        own_page: OwnPage | None = None,
        recognised: Recognised | None = None,
        **request: Any,
    ) -> Any:
        """Make one request, never repeated. ``None`` means there is no usable answer.

        With ``own_page`` a web page of the provider is an answer, even one that mentions a
        captcha, and a redirect comes back as :class:`Redirect` for the caller to follow. A
        page with a mark of Imperva or Cloudflare is an answer only if ``recognised``.
        """
        if len(self.calls) >= MAX_REQUESTS:
            raise StoppedError(Outcome.LIMIT)
        if self.calls:
            await self.pause(PAUSE_SECONDS)
        response: httpx.Response | None = None
        payload = None
        try:
            response = await self.client.request(method, url, follow_redirects=False, **request)
        except httpx.TransportError:
            outcome = Outcome.NETWORK
        except (ConnectorError, httpx.HTTPError, httpx.InvalidURL, UnicodeError):
            outcome = Outcome.NOT_UNDERSTOOD
        else:
            outcome, payload = _classify(response, reader, own_page, recognised)
            if isinstance(payload, Element) and outcome is not Outcome.BOT_PROTECTION:
                self.marked |= any(mark in _text(response) for mark in _PROTECTION)
        self._remember(operation, payload)
        self._note(operation, outcome, response)
        if login and outcome is not Outcome.OK:
            raise StoppedError(_login_outcome(outcome, response))
        refused = outcome is Outcome.REFUSED and not may_refuse
        if response is None or refused or outcome in _ALWAYS_STOP:
            raise StoppedError(outcome)
        return payload if outcome is Outcome.OK else None

    def _note(self, operation: str, outcome: Outcome, response: httpx.Response | None) -> None:
        status = None if response is None else response.status_code
        self.calls.append({"operation": operation, "outcome": outcome, "http_status": status})
        print(f"  {operation}: {outcome}")

    def _remember(self, operation: str, payload: Any) -> None:
        if payload is None or isinstance(payload, Redirect):
            return
        if isinstance(payload, Element):
            self._remember_page(payload)
            return
        self.answers.setdefault(operation, []).append(payload)
        for found in dicts(payload):
            self.keys.update(map(str, found))
        for key, value in leaves(payload):
            if is_kept(key, value):
                continue
            text = text_of(value)
            self.received.update(words(text))
            if len(text) >= 4 and text.isdigit():
                self.numbers.add(text)
            name = key.casefold()
            if "token" in name and "type" not in name and len(text) >= 8:
                self.secrets.add(text)

    def _remember_page(self, page: Element) -> None:
        """Texts and values of a page are data. Its tag and attribute names are not added."""
        for element in page.iter():
            for text in (element.text, element.tail, *element.attributes.values()):
                self.received.update(words(text))
                if len(text) >= 4 and text.strip().isdigit():
                    self.numbers.add(text.strip())


def _login_outcome(outcome: Outcome, response: httpx.Response | None) -> Outcome:
    status = 0 if response is None else response.status_code
    refused = outcome in (Outcome.REFUSED, Outcome.PROVIDER_ERROR) or status in (400, 422)
    return Outcome.LOGIN_REFUSED if refused and outcome not in _ALWAYS_STOP else outcome


def build_report(
    provider: Provider[Any], recorder: Recorder, outcome: Outcome, facts: Any
) -> dict[str, Any]:
    """Everything that may be written."""
    shapes = {}
    for operation, answers in recorder.answers.items():
        merged = shape(
            answers,
            keep=STATUS_FIELDS,
            private=recorder.private,
            codes=provider.status_codes,
        )
        shapes[operation] = {"answers": len(answers), "shape": merged["<items>"]}
    return {
        "provider": provider.id,
        "result": outcome,
        "requests": recorder.calls,
        "facts": None if facts is None else asdict(facts),
        "shapes": shapes,
    }


def _parts(value: Any) -> Iterator[str | int]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _parts(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _parts(inner)
    elif isinstance(value, str | int) and not isinstance(value, bool):
        yield value


def _own_words(provider: Provider[Any]) -> set[str]:
    return {
        *TYPE_NAMES,
        ID_KEY,
        OTHER_KEY,
        *Outcome,
        *provider.operations,
        *(item.name for kind in provider.facts for item in fields(kind)),
        *provider.words,
        *("provider", "result", "requests", "facts", "shapes", "answers", "shape"),
        *("operation", "outcome", "http_status", provider.id),
    }


def is_private(text: str, provider: Provider[Any], recorder: Recorder) -> bool:
    """Check the final text against everything that was entered or received.

    This does not rely on ``shape`` having worked: every text in the result must be one of the
    script's own words, a safe field name or a status text, and credentials may appear nowhere.
    """
    parts = list(_parts(json.loads(text)))
    everything = "\n".join([text, *map(str, parts)]).casefold()
    if any(secret and secret.casefold() in everything for secret in recorder.secrets):
        return False
    allowed = _own_words(provider)
    allowed |= {key for key in recorder.keys if safe_key(key, recorder.private) == key}
    allowed |= {cookie_name(name, recorder.private) for name in recorder.cookie_names}
    if provider.pages:
        allowed |= PAGE_TAGS
    numbers = {str(part) for part in parts if isinstance(part, int)}
    texts = {part for part in parts if isinstance(part, str)} - allowed
    if provider.pages:
        texts = {text for text in texts if page_name(text) != text}
    return all(map(is_status_text, texts)) and not numbers & recorder.numbers


def _save(provider: Provider[Any], text: str, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{provider.id}-{datetime.now(TIME_ZONE):%Y-%m-%d}"
    number = 1
    while True:
        path = folder / (f"{name}.json" if number == 1 else f"{name}-{number}.json")
        try:
            with path.open("x", encoding="utf-8", newline="\n") as file:
                file.write(text)
        except FileExistsError:
            number += 1
        else:
            return path


def shown(path: Path) -> str:
    """A path as printed: within the project, without the folders above it."""
    project = OUTPUT.parent
    return path.relative_to(project).as_posix() if path.is_relative_to(project) else path.name


_INTRO = "It signs in once with your account and only reads; it never pays or submits anything."


def _introduce(provider: Provider[Any], folder: Path) -> None:
    print(f"This script looks at how {provider.name} describes your bills.")
    print(provider.intro or _INTRO)
    print(f"It makes at most {MAX_REQUESTS} requests, one per second, and can take a minute.")
    print("Your email, password and bills are not saved. Only the structure of the answers is:")
    print("field names, types, counts and status words.")
    print(f"The result goes to a new file in {shown(folder)}")
    print("Press Ctrl+C to stop at any time.")
    print()


def _ask() -> dict[str, str] | None:
    email = input("Email: ").strip()
    with warnings.catch_warnings():
        # Otherwise getpass falls back to showing the password while it is typed.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Password (not shown): ")
        except getpass.GetPassWarning:
            print("This terminal cannot hide the password. Use a normal terminal window.")
            return None
    if not email or not password:
        print("Both an email and a password are needed. Nothing was sent.")
        return None
    return {"email": email, "password": password}


async def _collect[F](provider: Provider[F], recorder: Recorder) -> tuple[Outcome, F | None]:
    try:
        facts = await provider.collect(recorder)
    except StoppedError as stopped:
        return stopped.outcome, None
    return recorder.ended, facts


def _write(
    provider: Provider[Any], recorder: Recorder, outcome: Outcome, facts: Any, folder: Path
) -> bool:
    """Say how the run ended and write the result, unless the last check fails."""
    print()
    if outcome is not Outcome.OK:
        print(f"Stopped early: {outcome}.")
        print(provider.explanations.get(outcome, _EXPLANATIONS[outcome]))
    report = build_report(provider, recorder, outcome, facts)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if not is_private(text, provider, recorder):
        print("The redaction check failed, so nothing was written. Please report this.")
        return False
    path = _save(provider, text, folder)
    print(f"Written: {shown(path)}")
    print("Please look through the file before sharing it. It should contain no names,")
    print("addresses, amounts, dates or numbers from your account.")
    return True


async def _session(
    provider: Provider[Any],
    entered: dict[str, str],
    transport: httpx.AsyncBaseTransport | None,
    pause: Pause,
    folder: Path,
) -> int:
    async with restricted_client(provider.hosts, transport=transport) as client:
        recorder = Recorder(client, entered, pause)
        outcome, facts = await _collect(provider, recorder)
        if not _write(provider, recorder, outcome, facts, folder):
            return 1
        if outcome is not Outcome.OK:
            return 1
        if provider.afterwards:
            try:
                await provider.afterwards(recorder)
            except (KeyboardInterrupt, asyncio.CancelledError):
                print("\nStopped waiting. The result file stays.")
        return 0


def _run(
    provider: Provider[Any],
    transport: httpx.AsyncBaseTransport | None,
    pause: Pause,
    folder: Path,
) -> int:
    _introduce(provider, folder)
    entered = (provider.ask or _ask)()
    if entered is None:
        return 1
    print("Asking the provider:")
    return asyncio.run(_session(provider, entered, transport, pause, folder))


def _describe(error: BaseException) -> str:
    """The type and place of an error, never its message."""
    here = Path(__file__).parent
    frames = [
        f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).parent == here
    ]
    place = f" at {Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else ""
    return f"{type(error).__name__}{place}"


def run(
    provider: Provider[Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    pause: Pause = asyncio.sleep,
    folder: Path = OUTPUT,
) -> int:
    """Run one discovery and return the exit code. Only tests replace the defaults."""
    try:
        return _run(provider, transport, pause, folder)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Nothing was written.")
        return 130
    except Exception as error:  # a traceback could show account data
        print(f"\nUnexpected problem ({_describe(error)}). No result was written.")
        return 1
