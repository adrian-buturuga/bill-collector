"""Checks that every request passes before any route, and headers on every response."""

import logging
import re
from collections.abc import Callable, Iterable
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bill_collector.config import Settings
from bill_collector.connectors.base import LONGEST_PASTE

_log = logging.getLogger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
STATIC_PATH = "/static/"

_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; frame-ancestors 'none'; form-action 'self'; "
        "base-uri 'none'; object-src 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
}
_BODY_LIMIT = 64 * 1024
# One form takes a pasted text: a character can take twelve bytes there, and the two tokens of
# the form come with it.
_PASTE_PATH = re.compile(r"/accounts/[^/]+/signin/answer")
_PASTE_BODY_LIMIT = LONGEST_PASTE * 12 + 1024
_HSTS = "max-age=31536000"
_FORM = "application/x-www-form-urlencoded"

_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::\d{1,5})?", re.IGNORECASE)
_ADDRESS_WITH_PORT = re.compile(r"\[([^\]]+)\](?::\d+)?|([0-9.]+):\d+")

type Address = IPv4Address | IPv6Address


def _address(text: str) -> Address | None:
    """An address as proxies write it, possibly with a port."""
    match = _ADDRESS_WITH_PORT.fullmatch(text.strip())
    try:
        address = ip_address((match[1] or match[2]) if match else text.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_forwarding(name: bytes) -> bool:
    return name == b"forwarded" or name.startswith(b"x-forwarded-")


class TrustedProxies:
    """Learns the visitor's address and scheme from proxies the owner has named."""

    def __init__(self, proxies: Iterable[str]) -> None:
        """Each proxy is an address or a network."""
        self._networks = [ip_network(proxy) for proxy in proxies]

    def _trusts(self, address: Address) -> bool:
        return any(address in network for network in self._networks)

    def _client(self, peer: Address, forwarded: Iterable[str]) -> Address:
        """The right-most address that is not a trusted proxy; those left of it may be forged."""
        client = peer
        for entry in reversed(list(forwarded)):
            address = _address(entry)
            if address is None or not self._trusts(client):
                break
            client = address
        return client

    def apply(self, scope: Scope) -> Scope:
        """The request as the visitor sent it. No forwarding header is ever passed on."""
        headers = Headers(scope=scope)
        kept = [(name, value) for name, value in scope["headers"] if not _is_forwarding(name)]
        scope = {**scope, "headers": kept}
        peer = _address(scope["client"][0]) if scope.get("client") else None
        if peer is None or not self._trusts(peer):
            return scope
        client = self._client(peer, ",".join(headers.getlist("x-forwarded-for")).split(","))
        if client != peer:
            scope["client"] = (str(client), 0)
        proto = ",".join(headers.getlist("x-forwarded-proto")).split(",")[-1].strip().lower()
        if proto in ("http", "https"):
            scope["scheme"] = proto
        return scope


async def _read_body(receive: Receive, limit: int) -> Message | None:
    """The whole body in one message, or ``None`` if it is over the limit.

    If the visitor leaves before the end, the message says that instead.

    Counting what arrives, rather than believing Content-Length, also covers chunked bodies.
    """
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return message
        body += message.get("body", b"")
        if len(body) > limit:
            return None
        if not message.get("more_body", False):
            return {"type": "http.request", "body": bytes(body), "more_body": False}


def _replay(message: Message, receive: Receive) -> Receive:
    waiting = [message]

    async def replay() -> Message:
        return waiting.pop() if waiting else await receive()

    return replay


class Shield:
    """Middleware around the whole application."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Settings,
        error_page: Callable[[Request, int], Response],
    ) -> None:
        """``error_page`` renders the page for a refused or failed request."""
        self._app = app
        self._error_page = error_page
        self._proxies = TrustedProxies(settings.trusted_proxies)
        self._public = settings.public_url
        self._https = settings.public_url.startswith("https://")
        self._public_host = urlsplit(settings.public_url).hostname or ""
        self._hosts = frozenset((*settings.allowed_hosts, self._public_host))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one request. There are no WebSockets, so those are refused."""
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
        elif scope["type"] == "http":
            await self._handle(self._proxies.apply(scope), receive, send)
        else:
            await send({"type": "websocket.close", "code": 1008})

    async def _handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        path = scope["path"]

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                self._set_headers(message, path)
            await send(message)

        async def pass_on() -> int | None:
            """Let the application answer; the status to answer with if it could not."""
            limit = _PASTE_BODY_LIMIT if _PASTE_PATH.fullmatch(path) else _BODY_LIMIT
            body = await _read_body(receive, limit)
            if body is None:
                return 413
            if body["type"] == "http.disconnect":
                return None
            try:
                await self._app(scope, _replay(body, receive), send_with_headers)
            except Exception:
                if started:
                    raise
                _log.exception("request failed")
                return 500
            return None

        request = Request(scope)
        status = self._refusal(request) or await pass_on()
        if status is not None:
            await self._error_page(request, status)(scope, receive, send_with_headers)

    def _set_headers(self, message: Message, path: str) -> None:
        headers = MutableHeaders(scope=message)
        headers.update(_HEADERS)
        if self._https:
            headers["strict-transport-security"] = _HSTS
        # Static files may be kept, but the browser asks whether they have changed.
        is_file = path.startswith(STATIC_PATH) and message["status"] in (200, 206, 304)
        headers["cache-control"] = "no-cache" if is_file else "no-store"

    def _refusal(self, request: Request) -> int | None:
        """The status to refuse a request with, if it must be."""
        hosts = request.headers.getlist("host")
        match = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
        if match is None or match[1].strip("[]").lower() not in self._hosts:
            return 400
        if request.method in SAFE_METHODS:
            return None
        if not self._is_same_site(request, match[1].strip("[]").lower()):
            return 403
        # Everything we accept is a plain form, so the other parsers stay out of reach.
        content_type = request.headers.get("content-type", _FORM)
        return None if content_type.partition(";")[0].strip().lower() == _FORM else 415

    def _is_same_site(self, request: Request, hostname: str) -> bool:
        """Whether a change was asked for by one of our own pages, as far as is known.

        Tools other than browsers send neither header; they still need a form token.
        """
        origins = request.headers.getlist("origin")
        site = request.headers.get("sec-fetch-site")
        if not origins:
            return site in (None, "same-origin", "none")
        if origins == ["null"]:
            return site == "same-origin"
        return len(origins) == 1 and origins[0] in self._own_origins(request, hostname)

    def _own_origins(self, request: Request, hostname: str) -> tuple[str, ...]:
        scheme = request.scope["scheme"]
        if self._https and scheme == "http" and hostname == self._public_host:
            # A page of ours fetched without encryption may have been replaced on the way.
            return (self._public,)
        return (self._public, f"{scheme}://{request.headers['host'].lower()}")
