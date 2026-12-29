"""The only way connectors reach the network, and the error mapping they share."""

import asyncio
import json
import re
import zlib
from collections.abc import Callable, Collection
from decimal import Decimal
from typing import Any, Protocol, cast, runtime_checkable

import httpx

from bill_collector.connectors.base import Connector, ConnectorError, ErrorCategory
from bill_collector.connectors.pages import PageError

BODY_LIMIT = 5 * 1024 * 1024
_TIMEOUT_SECONDS = 30.0
_MAX_REDIRECTS = 5
_COMPRESSED = frozenset({"gzip", "x-gzip", "deflate"})

# What may stand before the first element. A comment ends at its first "-->" and nothing is
# tried twice, so a hostile page costs no time.
_PROLOG = r"(?:\s|<\?xml[^>]*>|<!--(?:(?!-->).)*-->)*+"
# The name has to end there: "<header" and "<body-list" start no page.
_HTML = re.compile(_PROLOG + r"<(?:!doctype\s+html|html|head|body|script)(?![\w.:-])", re.DOTALL)
_SOAP = re.compile(_PROLOG + r"<(?:[\w.-]+:)?envelope\b", re.DOTALL)
_BOT_MARKS = ("incapsula", "imperva", "captcha", "cf-chl")


def _normalise(host: str) -> str:
    return host.lower().removesuffix(".")


def _unreadable(detail_key: str) -> ConnectorError:
    return ConnectorError(ErrorCategory.FORMAT_CHANGED, detail_key)


def _decoder(response: httpx.Response) -> "zlib._Decompress | None":
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        return None
    if encoding not in _COMPRESSED:
        raise _unreadable("unsupported_encoding")
    # Adding 32 makes zlib recognise both the gzip and the zlib header.
    return zlib.decompressobj(zlib.MAX_WBITS + 32)


async def _read_limited(response: httpx.Response) -> bytes:
    """The decoded body, without ever holding much more than the limit."""
    decoder = _decoder(response)
    body = bytearray()
    received = 0
    async for chunk in cast(httpx.AsyncByteStream, response.stream):
        received += len(chunk)
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk, BODY_LIMIT + 1 - len(body))
            except zlib.error:
                raise _unreadable("broken_encoding") from None
        body += chunk
        if max(received, len(body)) > BODY_LIMIT:
            raise _unreadable("response_too_large")
    if decoder is not None and received and (not decoder.eof or decoder.unused_data):
        raise _unreadable("broken_encoding")
    return bytes(body)


class _Guard(httpx.AsyncBaseTransport):
    """Checks every request, including each redirect, and limits every response."""

    def __init__(self, hosts: frozenset[str], inner: httpx.AsyncBaseTransport) -> None:
        self._hosts = frozenset(map(_normalise, hosts))
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        allowed = _normalise(url.raw_host.decode("ascii")) in self._hosts
        # httpx leaves out the port when it is the scheme's default.
        if url.scheme != "https" or url.port not in (None, 443) or not allowed:
            raise _unreadable("host_not_allowed")
        # Neither may name a server other than the one that was just checked.
        request.headers["host"] = url.netloc.decode("ascii")
        request.extensions.pop("sni_hostname", None)
        request.headers["accept-encoding"] = "gzip"
        response = await self._inner.handle_async_request(request)
        try:
            body = await _read_limited(response)
        finally:
            await cast(httpx.AsyncByteStream, response.stream).aclose()
        headers = response.headers.copy()
        for name in ("content-encoding", "content-length", "transfer-encoding"):
            headers.pop(name, None)
        return httpx.Response(
            response.status_code, headers=headers, content=body, extensions=response.extensions
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def restricted_client(
    hosts: frozenset[str], *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """A client that only speaks HTTPS to exactly these hosts, on port 443.

    Proxy and netrc settings of the environment are ignored. ``transport`` is for simulated
    responses; the checks apply to it as well. A client keeps cookies, so each account
    needs its own.
    """
    if transport is None:
        transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False)
    return httpx.AsyncClient(
        transport=_Guard(hosts, transport),
        timeout=_TIMEOUT_SECONDS,
        follow_redirects=True,
        max_redirects=_MAX_REDIRECTS,
        trust_env=False,
    )


@runtime_checkable
class SuppliesTransport(Protocol):
    """A connector that answers its own requests, without a network."""

    @property
    def transport(self) -> httpx.AsyncBaseTransport:
        """What replaces the network."""
        ...


def client_for(connector: Connector) -> httpx.AsyncClient:
    """The client to put in a connector's context.

    Only a connector whose hosts are all under ``.invalid``, which never exist, may bring
    its own transport; a real one could use that to switch off TLS verification.
    """
    hosts = connector.manifest.hosts
    transport = None
    if isinstance(connector, SuppliesTransport) and all(h.endswith(".invalid") for h in hosts):
        transport = connector.transport
    return restricted_client(hosts, transport=transport)


def _status_category(status: int) -> ErrorCategory | None:
    """``None`` for success and for 401 and 403, whose meaning depends on the connector."""
    if 200 <= status < 300 or status in (401, 403):
        return None
    if status == 429:
        return ErrorCategory.RATE_LIMITED
    if status == 408 or status >= 500:
        return ErrorCategory.PROVIDER_UNAVAILABLE
    return ErrorCategory.FORMAT_CHANGED


def _is_refusal(body: str) -> bool:
    """Whether JSON is Imperva's small answer instead of data. Broken JSON is not."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and any(key.casefold() == "incidentid" for key in data)


def _text(response: httpx.Response) -> str:
    return response.content.decode("utf-8", errors="replace").removeprefix("\ufeff")


def is_markup(response: httpx.Response) -> bool:
    """Whether the body really starts as a web page, whatever its label says."""
    return bool(_HTML.match(_text(response).casefold()))


def is_html(response: httpx.Response) -> bool:
    """Whether a web page came back, judged by the content and, if it is unclear, the label.

    What starts like JSON and a SOAP envelope are data however they are labelled.
    """
    body = _text(response)
    if not body.strip() or body.lstrip().startswith(("{", "[")):
        return False
    body = body.casefold()
    labelled = "text/html" in response.headers.get("content-type", "").lower()
    return bool(_HTML.match(body) or (labelled and not _SOAP.match(body)))


def _is_expected(response: httpx.Response, own_page: Callable[[str], bool] | None) -> bool:
    """Whether the judge of a step recognises a page, which then may bear a bot mark.

    A status that refuses is not overruled by what the page holds, and JSON is no page.
    """
    status = response.status_code
    if own_page is None or status in (401, 403, 429) or status >= 500 or not is_html(response):
        return False
    try:
        return own_page(_text(response))
    except PageError:
        return False


def _is_bot_page(response: httpx.Response) -> bool:
    """Whether bot protection answered instead of the provider.

    Judged by the content, because some services label their data as a web page. Data may
    well mention a captcha, so what starts like JSON counts only as Imperva's own refusal and
    a SOAP envelope not at all.
    """
    body = _text(response)
    if body.lstrip().startswith(("{", "[")):
        return _is_refusal(body.lstrip())
    return is_html(response) and any(mark in body.casefold() for mark in _BOT_MARKS)


async def send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    json: Any = None,
    content: bytes | None = None,
    accept_status: Collection[int] = (),
    follow_redirects: bool = True,
    own_page: Callable[[str], bool] | None = None,
) -> httpx.Response:
    """Make a request, turning failures into :class:`ConnectorError`.

    The response is a success, a 401, a 403 or a status in ``accept_status``; the connector
    decides what those mean. A page of bot protection is ``BLOCKED``, and so is every page with
    the word captcha or a mark of Imperva or Cloudflare, unless ``own_page`` says of its text
    that it is the page this step expects. It has to recognise that by the parsed structure,
    never by words. It is not asked about a status of 401, 403, 429 or 5xx. It runs in another
    thread, as parsing a large page takes seconds, so it must change nothing.
    With ``follow_redirects=False`` it may also be a redirect, for reading ``Location``.

    Every host in a manifest must be trusted with the credentials. A redirect from one to
    another drops ``Authorization``, and cookies stay with their domain, but other headers
    are passed on, and after a 307 or 308 so is the body.
    """
    try:
        response = await client.request(
            method,
            url,
            params=params,
            headers=headers,
            data=data,
            json=json,
            content=content,
            follow_redirects=follow_redirects,
        )
    except UnicodeError:
        # The error quotes the value that could not be encoded, which may be a token.
        raise _unreadable("bad_request") from None
    except httpx.TransportError:
        raise ConnectorError(ErrorCategory.PROVIDER_UNAVAILABLE, "network_error") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise _unreadable("bad_response") from None
    if _is_bot_page(response) and not (
        own_page is not None and await asyncio.to_thread(_is_expected, response, own_page)
    ):
        raise ConnectorError(ErrorCategory.BLOCKED, "bot_page")
    if not follow_redirects and response.has_redirect_location:
        return response
    category = _status_category(response.status_code)
    if category is not None and response.status_code not in accept_status:
        raise ConnectorError(category, "http_status")
    return response


def _each_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("an object names a key twice")
    return found


def _not_a_number(name: str) -> None:
    raise ValueError("NaN and infinity are not JSON")


def parse_json(response: httpx.Response) -> Any:
    """The body as JSON; anything else means the provider's format changed.

    Fractions are read as :class:`~decimal.Decimal`, so that no amount becomes a float. An
    object that names a key twice is refused: one of the two values would be lost.
    """
    try:
        return response.json(
            parse_float=Decimal, parse_constant=_not_a_number, object_pairs_hook=_each_once
        )
    except (ValueError, ArithmeticError, RecursionError):
        raise _unreadable("not_json") from None
