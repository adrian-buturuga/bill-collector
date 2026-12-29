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
# A value the provider sent is searched for inside the result only from this length: a shorter
# one, such as the "1" of an option, would be found in any file.
MIN_SECRET = 8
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
    # Whether a result that fails the last check is written without the parts that fail it.
    partial: bool = False
    # What goes on after the result has been written.
    afterwards: "Callable[[Recorder], Awaitable[None]] | None" = None
    # Says, when that has ended, whether the result is written once more, to a new file.
    rewrite: Callable[[], bool] | None = None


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


def cookie_name(name: str) -> str:
    """The parts of a cookie name that are words of the page vocabulary, or ``<key>``."""
    known = [
        part
        for part in re.split(r"[_-]+", name)
        if part and not re.search(r"\d", part) and page_name(part) == part
    ]
    return "_".join(known) or OTHER_KEY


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


def _invisible(element: Element) -> bool:
    """What invisible reCAPTCHA puts into ordinary pages: nothing there is to be solved."""
    attributes = element.attributes
    return (
        element.tag in ("script", "button")
        or attributes.get("type") == "hidden"
        or attributes.get("data-size") == "invisible"
        or "data-badge" in attributes
        or "grecaptcha-badge" in attributes.get("class", "").split()
        or "size=invisible" in attributes.get("src", "")
    )


_WIDGETS = ("g-recaptcha", "h-captcha", "cf-turnstile")
# On these, an id, class, name or source that names a captcha is one to be solved.
_CHALLENGE_TAGS = ("img", "input", "iframe", "frame")


def _captcha_element(element: Element) -> bool:
    attributes = element.attributes
    named = ["name"]
    if element.tag in _CHALLENGE_TAGS:
        named += ["id", "class", "src"]
    return (
        "data-sitekey" in attributes
        or any("captcha" in attributes.get(key, "").casefold() for key in named)
        or any(widget in attributes.get("class", "").split() for widget in _WIDGETS)
    )


def asks_captcha(page: Element) -> bool:
    """A captcha the visitor has to solve, not only the script or the badge of one."""
    return any(_captcha_element(e) and not _invisible(e) for e in page.find_all())


def has_invisible_captcha(page: Element) -> bool:
    """A captcha that works unseen, and may refuse a script without saying so."""
    for element in page.find_all():
        if element.tag == "script":
            source = element.attributes.get("src", "") + element.text
            if "captcha" in source.casefold():
                return True
        elif _invisible(element) and _captcha_element(element):
            return True
    return False


def reply_asks_captcha(reply: Any) -> bool:
    """Whether a JSON reply asks for one: a key that says so, or a text that names it.

    A reply that says it worked may well mention one; there only a key switched on counts.
    """
    worked = isinstance(reply, dict) and str(reply.get("success")).casefold() in ("true", "1")
    waiting = [reply]
    while waiting:
        value = waiting.pop()
        if isinstance(value, dict):
            for key, inner in value.items():
                # Only what such a key holds is read as text: of a deep reply, all of it
                # again for every level would take minutes.
                if "captcha" in str(key).casefold():
                    said = str(inner).casefold()
                    on = said in ("true", "1") if worked else inner and said not in ("false", "0")
                    if on:
                        return True
                waiting.append(inner)
        elif isinstance(value, list):
            waiting.extend(value)
        elif not worked and isinstance(value, str) and "captcha" in value.casefold():
            return True
    return False


def _speaks_of_captcha(page: Element) -> bool:
    """Whether the text a visitor sees has the word."""
    return any(
        "captcha" in text.casefold()
        for element in page.iter()
        for text in (element.tail, "" if element.tag in ("script", "style") else element.text)
    )


def _stands_against(
    response: httpx.Response, payload: Any, recognised: Recognised, own_site: Recognised | None
) -> Outcome | None:
    """Why an answer of a provider with web pages cannot be accepted, if it cannot.

    A page with the content that the step expects is the provider's own, whatever else it
    carries. Any other body must have neither a captcha nor a mark of bot protection. On a
    page that shows it belongs to the provider's site, the word "captcha" alone is a notice.
    """
    if isinstance(payload, Element):
        if recognised(payload):
            return None
        own = own_site is not None and own_site(payload)
        if asks_captcha(payload) or (not own and _speaks_of_captcha(payload)):
            return Outcome.BOT_PROTECTION
    elif reply_asks_captcha(payload):
        return Outcome.BOT_PROTECTION
    marked = any(mark in _text(response) for mark in _PROTECTION)
    return Outcome.BOT_PROTECTION if marked else None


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
    recognised: Recognised | None,
    own_site: Recognised | None,
) -> tuple[Outcome, Any]:
    status = response.status_code
    if recognised and status in (301, 302, 303) and response.has_redirect_location:
        return _redirect(response)
    readable, payload, reported = True, None, False
    try:
        payload, reported = reader(response.content)
    except UnreadableError:
        readable = False
    if recognised:
        page = _stands_against(response, payload, recognised, own_site)
    else:
        page = _page(response, readable)
    if page is not None:
        # What a provider with web pages sent is kept, to say whether it asked for a captcha.
        return page, payload if recognised else None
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
    # Whether an unexpected page asked for a captcha.
    challenged: bool = False
    # Whether a page carried a captcha that works unseen.
    unseen_captcha: bool = False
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

    def protect(self, value: str) -> None:
        """Keep a value that the provider sent out of the result.

        A short value, or one made only of the script's own words, is not searched for inside
        other words: it can be no secret, and would be found in any file.
        """
        self.received.update(words(value))
        if len(value) >= 4 and value.isdigit():
            self.numbers.add(value)
        if len(value) >= MIN_SECRET and page_name(value) != value:
            self.secrets.add(value)

    async def call(
        self,
        operation: str,
        method: str,
        url: str,
        *,
        reader: Reader,
        login: bool = False,
        may_refuse: bool = False,
        tolerant: bool = False,
        recognised: Recognised | None = None,
        own_site: Recognised | None = None,
        **request: Any,
    ) -> Any:
        """Make one request, never repeated. ``None`` means there is no usable answer.

        ``recognised`` is for a provider with web pages: a redirect then comes back as
        :class:`Redirect` for the caller to follow, and a page is an answer if it has what the
        step expects or carries neither a captcha nor a mark of bot protection; ``own_site``
        says whether a page shows it belongs to the provider, which makes the word "captcha"
        a mere notice. With
        ``tolerant`` a web page with a status such as 404 is an error and does not stop.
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
            outcome, payload = _classify(response, reader, recognised, own_site)
            outcome = self._seen(response, outcome, payload, tolerant)
        self._remember(operation, payload)
        self._note(operation, outcome, response)
        if login and outcome is not Outcome.OK:
            raise StoppedError(_login_outcome(outcome, response))
        refused = outcome is Outcome.REFUSED and not may_refuse
        if response is None or refused or outcome in _ALWAYS_STOP:
            raise StoppedError(outcome)
        return payload if outcome is Outcome.OK else None

    def _seen(
        self, response: httpx.Response, outcome: Outcome, payload: Any, tolerant: bool
    ) -> Outcome:
        """Note what a page showed, and let a missing one not stop a ``tolerant`` request."""
        status = response.status_code
        if isinstance(payload, Element):
            self.unseen_captcha |= has_invisible_captcha(payload)
        missing = 400 <= status < 500 and status not in (401, 403, 429)
        if outcome is Outcome.BOT_PROTECTION:
            page = isinstance(payload, Element)
            self.challenged |= asks_captcha(payload) if page else reply_asks_captcha(payload)
        elif isinstance(payload, Element):
            self.marked |= any(mark in _text(response) for mark in _PROTECTION)
        return (
            Outcome.HTTP_ERROR if tolerant and missing and outcome is Outcome.WEB_PAGE else outcome
        )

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


async def attempt(recorder: Recorder, reading: Awaitable[None]) -> None:
    """Run the reading; however it ends, what was learned stays for the result."""
    try:
        await reading
    except StoppedError as stopped:
        recorder.ended = stopped.outcome
    except EOFError:
        raise
    except Exception as error:  # a traceback could show account data
        print(f"Unexpected problem ({_describe(error)}).")
        recorder.ended = Outcome.NOT_UNDERSTOOD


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
        *("operation", "outcome", "http_status", "left_out", provider.id),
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
    allowed |= {cookie_name(name) for name in recorder.cookie_names}
    if provider.pages:
        allowed |= PAGE_TAGS
    numbers = {str(part) for part in parts if isinstance(part, int)}
    texts = {part for part in parts if isinstance(part, str)} - allowed
    if provider.pages:
        texts = {text for text in texts if page_name(text) != text}
    return all(map(is_status_text, texts)) and not numbers & recorder.numbers


def _dumped(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2) + "\n"


def _without(report: dict[str, Any], left: list[str]) -> dict[str, Any]:
    facts = {name: value for name, value in report["facts"].items() if name not in left}
    shapes = {} if "shapes" in left else report["shapes"]
    return report | {"facts": facts | {"left_out": left}, "shapes": shapes}


def _checked(
    provider: Provider[Any], recorder: Recorder, report: dict[str, Any]
) -> tuple[str, list[str]] | None:
    """The text to write and what was left out of it; ``None`` if nothing may be written.

    The last check is the same for every attempt. A part that fails it is left out, if the
    provider allows that and the rest then passes.
    """
    text = _dumped(report)
    if is_private(text, provider, recorder):
        return text, []
    if not provider.partial or report["facts"] is None:
        return None
    parts = [*(name for name in report["facts"] if name != "complete"), "shapes"]
    left = parts
    if not is_private(_dumped(_without(report, left)), provider, recorder):
        return None
    for name in parts:  # put back, one by one, what passes
        fewer = [other for other in left if other != name]
        if is_private(_dumped(_without(report, fewer)), provider, recorder):
            left = fewer
    return _dumped(_without(report, left)), left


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


_UNSEEN_CAPTCHA_REFUSAL = (
    "The provider refused the login. The page has an invisible reCAPTCHA, so the refusal\n"
    "may be due to it and not to your password. Do not run this script again."
)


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
        explanation = provider.explanations.get(outcome, _EXPLANATIONS[outcome])
        if outcome is Outcome.LOGIN_REFUSED and recorder.unseen_captcha:
            explanation = _UNSEEN_CAPTCHA_REFUSAL
        print(explanation)
    checked = _checked(provider, recorder, build_report(provider, recorder, outcome, facts))
    if checked is None:
        print("The redaction check failed, so nothing was written. Please report this.")
        return False
    text, left = checked
    if left:
        print(f"Left out of the file, because the last check failed: {', '.join(left)}.")
        print("Please report this.")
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
        if not provider.afterwards:
            return 0
        code = await _go_on(provider.afterwards, recorder)
        if (
            provider.rewrite
            and provider.rewrite()
            and not _write(provider, recorder, outcome, facts, folder)
        ):
            return 1
        return code


async def _go_on(afterwards: Callable[[Recorder], Awaitable[None]], recorder: Recorder) -> int:
    """What follows the first result file; however it ends, that file stays."""
    try:
        await afterwards(recorder)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\nStopped waiting. The result file stays.")
    except Exception as error:  # a traceback could show account data
        print(f"\nUnexpected problem while waiting ({_describe(error)}). The result file stays.")
        return 1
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
