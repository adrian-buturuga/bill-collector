"""The administrator: setup, sign-in, sessions and form protection."""

import asyncio
import hmac
import re
import secrets
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from math import ceil
from typing import Annotated
from urllib.parse import urlencode

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, Form, Query
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from bill_collector.logs import SafeLogger
from bill_collector.storage.repo import Repo, WebSession
from bill_collector.web.rendering import Cookies, Renderer, is_htmx, page_address
from bill_collector.web.shield import SAFE_METHODS
from bill_collector.web.translations import Translator

MIN_PASSWORD = 12
MAX_PASSWORD = 1024

_IDLE = timedelta(hours=12)
_LONGEST = timedelta(days=7)
_TOUCH = timedelta(minutes=1)
_FREE_ATTEMPTS = 5
_FIRST_WAIT = timedelta(seconds=30)
_LONGEST_WAIT = timedelta(minutes=15)

_KNOWN_FOR = timedelta(days=180)
_KNOWN_LABEL = b"bill-collector known browser v1"
_KNOWN = re.compile(r"([A-Za-z0-9_-]{22}\.([0-9]{1,12}))\.([0-9a-f]{64})")

_NONCE = re.compile(r"[A-Za-z0-9_-]{43}")
_LOCAL_PATH = re.compile(r"/(?![/\\])[!-\[\]-~]*")
_LONGEST_PATH = 2048


class ThrottledError(Exception):
    """Too many failed attempts; ``seconds`` until the next one is allowed."""

    def __init__(self, seconds: int) -> None:
        """Carries only the wait."""
        super().__init__("too many failed attempts")
        self.seconds = seconds


class WrongSecretError(Exception):
    """The password or setup token is not right."""


class AlreadySetUpError(Exception):
    """There is an administrator already."""


class SignInRequiredError(Exception):
    """The request needs a session and has none."""


def new_setup_token(repo: Repo) -> str | None:
    """A token for first-run setup, or ``None`` if there is an administrator."""
    return None if repo.has_admin() else secrets.token_urlsafe(24)


def local_path(target: str) -> str:
    """The target if it is a path on this site, otherwise the home page."""
    is_local = len(target) <= _LONGEST_PATH and _LOCAL_PATH.fullmatch(target)
    return target if is_local else "/"


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(errors="replace"), expected.encode())


def _hash_token(token: str) -> str:
    return sha256(token.encode(errors="replace")).hexdigest()


def _normal(password: str) -> str:
    """Devices compose letters such as ă differently; they must give the same password."""
    return unicodedata.normalize("NFC", password)


class Throttle:
    """Makes everyone who shares it wait after repeated failures."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Start with no failures; the count does not survive a restart."""
        self._clock = clock
        self._failures = 0
        self._since: datetime | None = None

    @property
    def failures(self) -> int:
        """Attempts since the last success."""
        return self._failures

    def delay(self) -> timedelta:
        """How long to wait after the latest failure."""
        if self._failures < _FREE_ATTEMPTS:
            return timedelta()
        # Bounded, so that endless failures do not compute endless numbers.
        doublings = min(self._failures - _FREE_ATTEMPTS, 10)
        return min(_FIRST_WAIT * 2**doublings, _LONGEST_WAIT)

    def check(self) -> None:
        """Raise :class:`ThrottledError` during a wait. This does not extend it."""
        if self._since is None:
            return
        now = self._clock()
        # If the clock was set back, waiting for the old time could take forever.
        self._since = min(self._since, now)
        remaining = self._since + self.delay() - now
        if remaining > timedelta():
            raise ThrottledError(ceil(remaining.total_seconds()))

    def count(self) -> None:
        """Count an attempt as failed."""
        self._failures += 1
        self._since = self._clock()

    def clear(self) -> None:
        """Forget the failures after a success."""
        self._failures = 0
        self._since = None


class Lane:
    """Attempts that count, and wait, together.

    One is checked at a time: this bounds the memory Argon2 takes, and no attempt can slip
    past the throttle while others are still being checked.
    """

    def __init__(self, clock: Callable[[], datetime]) -> None:
        """Start with no failures."""
        self.throttle = Throttle(clock)
        self.attempt = asyncio.Lock()


@dataclass(frozen=True, slots=True)
class SignedIn:
    """What a browser gets to keep after signing in."""

    session: str = field(repr=False)
    known_browser: str = field(repr=False)


def _known_browser_mac(password_hash: str, claim: str) -> str:
    """Authenticates a known browser. A new password has a new hash, and so a new key."""
    key = hmac.digest(password_hash.encode(), _KNOWN_LABEL, "sha256")
    return hmac.digest(key, claim.encode(), "sha256").hex()


class Auth:
    """Knows who the administrator is and which browsers are signed in."""

    def __init__(
        self, repo: Repo, clock: Callable[[], datetime], setup_token: str | None = None
    ) -> None:
        """``setup_token`` is only accepted while there is no administrator."""
        self._repo = repo
        self._clock = clock
        self._setup_token = None if repo.has_admin() else setup_token
        self._hasher = PasswordHasher()
        # Anyone on the network can lock the first. The second keeps the owner's way in open.
        self._strangers = Lane(clock)
        self._known_browsers = Lane(clock)
        self._form_key = secrets.token_bytes(32)
        self._events = SafeLogger()

    def has_admin(self) -> bool:
        """Whether setup is done."""
        return self._repo.has_admin()

    def _report_failure(self, event: str, throttle: Throttle) -> None:
        self._events.info(event, attempt=throttle.failures)
        if throttle.delay():
            self._events.info("sign-in locked for a while", attempt=throttle.failures)

    def _check_setup_token(self, token: str) -> None:
        if self.has_admin():
            raise AlreadySetUpError
        throttle = self._strangers.throttle
        # Compared before the throttle: the token cannot be guessed, and whoever has it must
        # not be kept out by others trying.
        if self._setup_token is None or not _same(token, self._setup_token):
            throttle.check()
            throttle.count()
            self._report_failure("setup token refused", throttle)
            raise WrongSecretError
        throttle.clear()

    async def check_setup_token(self, token: str) -> None:
        """Raise unless this is the setup token; wrong ones are throttled like sign-ins."""
        async with self._strangers.attempt:
            self._check_setup_token(token)

    async def set_up(self, token: str, password: str) -> str:
        """Create the administrator with a password that :func:`password_problem` accepts.

        Returns the value that makes this browser known, so that strangers cannot lock the
        first sign-in. It opens no session.
        """
        async with self._strangers.attempt:
            self._check_setup_token(token)
            password_hash = await asyncio.to_thread(self._hasher.hash, _normal(password))
            if not self._repo.create_admin(password_hash, self._clock()):
                raise AlreadySetUpError
            self._setup_token = None
            self._events.info("administrator created")
        return self._new_known_browser(password_hash)

    async def sign_in(
        self, password: str, old_token: str | None, known_browser: str | None
    ) -> SignedIn:
        """Check the password and open a new session, ending the old one."""
        is_known = self._is_known(known_browser)
        lane = self._known_browsers if is_known else self._strangers
        async with lane.attempt:
            lane.throttle.check()
            # Counted before the slow check, so that an abandoned request still counts.
            lane.throttle.count()
            password_hash = self._repo.admin_password_hash()
            if password_hash is None or not await self._matches(password, password_hash):
                self._report_failure("sign-in failed", lane.throttle)
                raise WrongSecretError
            token = self._open_session(password_hash)
            lane.throttle.clear()
        if old_token:
            self._repo.delete_session(_hash_token(old_token))
        self._events.info("sign-in succeeded")
        return SignedIn(token, self._new_known_browser(password_hash))

    async def change_password(self, current: str, new: str, known_browser: str | None) -> str:
        """Replace the password with one that :func:`password_problem` accepts.

        The current one is checked and throttled as at sign-in. Every session ends. Returns the
        value that keeps this browser known.
        """
        lane = self._known_browsers if self._is_known(known_browser) else self._strangers
        async with lane.attempt:
            lane.throttle.check()
            lane.throttle.count()
            old_hash = self._repo.admin_password_hash()
            if old_hash is None or not await self._matches(current, old_hash):
                self._report_failure("password change refused", lane.throttle)
                raise WrongSecretError
            new_hash = await asyncio.to_thread(self._hasher.hash, _normal(new))
            if self._repo.admin_password_hash() != old_hash:
                # Changed from elsewhere meanwhile, so the current one was not current.
                raise WrongSecretError
            self._repo.change_admin_password(new_hash)
            lane.throttle.clear()
        self._events.info("password changed")
        return self._new_known_browser(new_hash)

    def _new_known_browser(self, password_hash: str) -> str:
        expiry = int((self._clock() + _KNOWN_FOR).timestamp())
        claim = f"{secrets.token_urlsafe(16)}.{expiry}"
        return f"{claim}.{_known_browser_mac(password_hash, claim)}"

    def _is_known(self, value: str | None) -> bool:
        """Whether this browser signed in, or did the setup, with the current password.

        That only earns it a throttle that strangers cannot lock.
        """
        match = _KNOWN.fullmatch(value or "")
        password_hash = self._repo.admin_password_hash()
        if match is None or password_hash is None:
            return False
        claim, expiry, mac = match.groups()
        if not _same(mac, _known_browser_mac(password_hash, claim)):
            return False
        remaining = int(expiry) - self._clock().timestamp()
        # One made while the clock was ahead would otherwise last longer.
        return 0 < remaining <= (_KNOWN_FOR + _TOUCH).total_seconds()

    async def _matches(self, password: str, password_hash: str) -> bool:
        if len(password) > MAX_PASSWORD:
            return False
        try:
            await asyncio.to_thread(self._hasher.verify, password_hash, _normal(password))
        except VerifyMismatchError:
            return False
        return True

    def _open_session(self, password_hash: str) -> str:
        now = self._clock()
        self._repo.delete_old_sessions(now - _LONGEST, now - _IDLE)
        token = secrets.token_urlsafe(32)
        session = WebSession(_hash_token(token), secrets.token_urlsafe(32), now, now)
        if not self._repo.add_session(session, password_hash):
            # The password was changed while the old one was being checked.
            raise WrongSecretError
        return token

    def session(self, token: str | None) -> WebSession | None:
        """The session this token belongs to, unless it has expired."""
        session = self._repo.get_session(_hash_token(token)) if token else None
        if session is None:
            return None
        now = self._clock()
        age, idle = now - session.created_at, now - session.last_seen_at
        # A session from the future was used while the clock was wrong and might never expire.
        if age >= _LONGEST or idle >= _IDLE or min(age, idle) < -_TOUCH:
            self._repo.delete_session(session.token_hash)
            return None
        if idle >= _TOUCH:
            self._repo.touch_session(session.token_hash, now)
        return session

    def sign_out(self, session: WebSession) -> None:
        """End a session."""
        self._repo.delete_session(session.token_hash)

    def form_token(self, nonce: str) -> str:
        """What a form shown without a session must send back along with its cookie."""
        return hmac.digest(self._form_key, nonce.encode(), "sha256").hex()

    def is_form_token(self, nonce: str | None, given: str) -> bool:
        """Whether cookie and form belong together and were made by us."""
        if nonce is None or not _NONCE.fullmatch(nonce):
            return False
        return _same(given, self.form_token(nonce))


def _auth(request: Request) -> Auth:
    auth: Auth = request.app.state.auth
    return auth


def _cookies(request: Request) -> Cookies:
    cookies: Cookies = request.app.state.cookies
    return cookies


def _renderer(request: Request) -> Renderer:
    renderer: Renderer = request.app.state.renderer
    return renderer


async def require_admin(request: Request) -> WebSession:
    """The administrator's session; without one, the visitor is sent to sign in."""
    session = _auth(request).session(_cookies(request).get(request, "session"))
    if session is None:
        raise SignInRequiredError
    request.state.session = session
    return session


type Admin = Annotated[WebSession, Depends(require_admin)]


async def require_csrf(request: Request, session: Admin) -> None:
    """Refuse a change whose form does not carry the token of this session."""
    if request.method in SAFE_METHODS:
        return
    given = (await request.form()).get("csrf_token")
    if not isinstance(given, str) or not _same(given, session.csrf_token):
        raise HTTPException(403)


# Every router with pages for the administrator is included with these.
SIGNED_IN = (Depends(require_admin), Depends(require_csrf))


def ask_to_sign_in(request: Request) -> Response:
    """The answer to a request that needs a session and has none."""
    if not _auth(request).has_admin():
        return RedirectResponse("/setup", 303)
    if request.method not in SAFE_METHODS:
        return _renderer(request).error(request, 401)
    target = page_address(request)
    query = "" if target == "/" else "?" + urlencode({"next": target})
    if is_htmx(request):
        # It would follow a redirect by itself and put the form into the page.
        return Response(status_code=401, headers={"HX-Redirect": "/signin" + query})
    return RedirectResponse("/signin" + query, 303)


def _form_page(
    request: Request,
    template: str,
    status: int = 200,
    *,
    errors: dict[str, str] | None = None,
    wait: int | None = None,
) -> HTMLResponse:
    """A form for visitors without a session. ``errors`` are texts by field, "" for the form."""
    cookies = _cookies(request)
    nonce = cookies.get(request, "form")
    # Kept if there is one, so that forms open in several tabs all work.
    if nonce is None or not _NONCE.fullmatch(nonce):
        nonce = secrets.token_urlsafe(32)
    response = _renderer(request).page(
        request,
        template,
        status=status,
        headers=None if wait is None else {"Retry-After": str(wait)},
        errors=errors or {},
        form_token=_auth(request).form_token(nonce),
        minimum=MIN_PASSWORD,
    )
    cookies.set(response, "form", nonce)
    return response


def _refused_form(
    request: Request, template: str, error: Exception, field: str, message: str
) -> Response:
    """The form again, after a wrong secret or during a wait."""
    if isinstance(error, ThrottledError):
        t = _renderer(request).translator(request)
        text = t("form.wait", seconds=error.seconds)
        return _form_page(request, template, 429, errors={"": text}, wait=error.seconds)
    return _form_page(request, template, 401, errors={field: message})


def remember_browser(request: Request, response: Response, value: str) -> None:
    """Keep the value that marks this browser as known."""
    max_age = int(_KNOWN_FOR.total_seconds())
    _cookies(request).set(response, "known_browser", value, max_age=max_age)


def password_problem(t: Translator, password: str, repeated: str) -> dict[str, str]:
    """What is wrong with a new password, by form field; empty if nothing is."""
    if len(_normal(password)) < MIN_PASSWORD:
        return {"password": t("form.password_short", minimum=MIN_PASSWORD)}
    if len(password) > MAX_PASSWORD:
        return {"password": t("form.password_long", maximum=MAX_PASSWORD)}
    if password != repeated:
        return {"password_repeat": t("form.password_differs")}
    return {}


public = APIRouter(default_response_class=HTMLResponse)
private = APIRouter(default_response_class=HTMLResponse)


@public.get("/setup")
async def setup_form(request: Request) -> Response:
    """Ask for the setup token and a password."""
    if _auth(request).has_admin():
        return RedirectResponse("/signin", 303)
    return _form_page(request, "setup.html")


@public.post("/setup")
async def set_up(
    request: Request,
    setup_token: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password_repeat: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    """Create the administrator."""
    auth = _auth(request)
    t = _renderer(request).translator(request)
    if auth.has_admin():
        raise HTTPException(409)
    if not auth.is_form_token(_cookies(request).get(request, "form"), csrf_token):
        return _form_page(request, "setup.html", 403, errors={"": t("form.expired")})
    try:
        await auth.check_setup_token(setup_token)
        if errors := password_problem(t, password, password_repeat):
            return _form_page(request, "setup.html", 422, errors=errors)
        known_browser = await auth.set_up(setup_token, password)
    except AlreadySetUpError:
        raise HTTPException(409) from None
    except (ThrottledError, WrongSecretError) as error:
        return _refused_form(request, "setup.html", error, "setup_token", t("setup.wrong_token"))
    response = RedirectResponse("/signin", 303)
    remember_browser(request, response, known_browser)
    return response


@public.get("/signin")
async def sign_in_form(
    request: Request, target: Annotated[str, Query(alias="next")] = "/"
) -> Response:
    """Ask for the password."""
    auth = _auth(request)
    if not auth.has_admin():
        return RedirectResponse("/setup", 303)
    if auth.session(_cookies(request).get(request, "session")):
        return RedirectResponse(local_path(target), 303)
    return _form_page(request, "signin.html")


@public.post("/signin")
async def sign_in(
    request: Request,
    target: Annotated[str, Query(alias="next")] = "/",
    password: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    """Open a session."""
    auth, cookies = _auth(request), _cookies(request)
    t = _renderer(request).translator(request)
    if not auth.has_admin():
        return RedirectResponse("/setup", 303)
    if not auth.is_form_token(cookies.get(request, "form"), csrf_token):
        return _form_page(request, "signin.html", 403, errors={"": t("form.expired")})
    try:
        signed_in = await auth.sign_in(
            password, cookies.get(request, "session"), cookies.get(request, "known_browser")
        )
    except (ThrottledError, WrongSecretError) as error:
        message = t("signin.wrong_password")
        return _refused_form(request, "signin.html", error, "password", message)
    response = RedirectResponse(local_path(target), 303)
    cookies.set(response, "session", signed_in.session, max_age=int(_LONGEST.total_seconds()))
    remember_browser(request, response, signed_in.known_browser)
    cookies.delete(response, "form")
    return response


@private.post("/signout")
async def sign_out(request: Request, session: Admin) -> Response:
    """End the session. The browser stays known."""
    _auth(request).sign_out(session)
    request.app.state.signins.forget_session(session.token_hash)
    response = RedirectResponse("/signin", 303)
    _cookies(request).delete(response, "session")
    return response
