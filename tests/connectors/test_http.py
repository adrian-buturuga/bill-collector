import asyncio
import gzip
import ssl
import subprocess
import sys
import traceback
import zlib
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bill_collector.connectors.base import ConnectorError, ErrorCategory, SessionExpired
from bill_collector.connectors.http import (
    BODY_LIMIT,
    _Guard,
    client_for,
    parse_json,
    restricted_client,
    send,
)
from bill_collector.connectors.pages import parse
from bill_collector.connectors.simulated import SimulatedConnector

HOSTS = frozenset({"ppcenergy.ro"})
URL = "https://ppcenergy.ro/bills"
Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler | None = None) -> None:
        self.seen: list[httpx.Request] = []
        self._handler = handler or (lambda request: httpx.Response(200, content=b"ok"))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self._handler(request)


def get(recorder: Recorder, url: str = URL, **kwargs: Any) -> httpx.Response:
    async def run() -> httpx.Response:
        async with restricted_client(HOSTS, transport=httpx.MockTransport(recorder)) as client:
            return await client.get(url, **kwargs)

    return asyncio.run(run())


def failure(recorder: Recorder, url: str = URL) -> ConnectorError:
    with pytest.raises(ConnectorError) as caught:
        get(recorder, url)
    return caught.value


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.test/",
        "https://ppcenergy.ro.evil.test/",
        "https://evilppcenergy.ro/",
        "https://www.ppcenergy.ro/",
        "https://ppcenergy.ro@evil.test/",
        "http://ppcenergy.ro/",
        "https://ppcenergy.ro:8443/",
        "https://ppcenergy.ro../",
    ],
)
def test_refused_before_anything_is_sent(url: str) -> None:
    recorder = Recorder()
    assert failure(recorder, url).category is ErrorCategory.FORMAT_CHANGED
    assert recorder.seen == []


@pytest.mark.parametrize(
    "url", ["https://PPCEnergy.RO/", "https://ppcenergy.ro./", "https://ppcenergy.ro:443/"]
)
def test_allowed_spellings_of_the_host(url: str) -> None:
    assert get(Recorder(), url).text == "ok"


@pytest.mark.parametrize(
    "target", ["https://evil.test/", "http://ppcenergy.ro/", "https://ppcenergy.ro:8443/"]
)
def test_redirect_is_checked_before_it_is_followed(target: str) -> None:
    recorder = Recorder(lambda request: httpx.Response(302, headers={"location": target}))
    failure(recorder)
    assert [str(r.url) for r in recorder.seen] == [URL]


def test_allowed_redirect_is_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bills":
            return httpx.Response(302, headers={"location": "/new"})
        return httpx.Response(200, content=b"moved")

    assert get(Recorder(handler)).text == "moved"


def test_at_most_five_redirects() -> None:
    recorder = Recorder(lambda request: httpx.Response(302, headers={"location": URL}))
    with pytest.raises(httpx.TooManyRedirects):
        get(recorder)
    assert len(recorder.seen) == 6


def test_host_header_and_sni_cannot_point_elsewhere() -> None:
    recorder = Recorder()
    get(
        recorder,
        headers={"host": "evil.test"},
        extensions={"sni_hostname": "evil.test"},
    )
    assert recorder.seen[0].headers["host"] == "ppcenergy.ro"
    assert "sni_hostname" not in recorder.seen[0].extensions


def test_client_settings() -> None:
    client = restricted_client(HOSTS)
    assert client.timeout == httpx.Timeout(30.0)
    assert client.max_redirects == 5
    assert client.trust_env is False


class Chunks(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), 65536):
            yield self._body[start : start + 65536]


def respond(body: bytes, encoding: str | None = None) -> Recorder:
    headers = {"content-encoding": encoding} if encoding else {}
    # A stream, as from a network: with content=, httpx would decode while building it.
    return Recorder(lambda request: httpx.Response(200, headers=headers, stream=Chunks(body)))


def test_body_at_the_limit_is_accepted() -> None:
    assert len(get(respond(b"x" * BODY_LIMIT)).content) == BODY_LIMIT


@pytest.mark.parametrize(
    "body, encoding",
    [
        (b"x" * (BODY_LIMIT + 1), None),
        (gzip.compress(bytes(4 * BODY_LIMIT)), "gzip"),
        (zlib.compress(bytes(BODY_LIMIT + 1)), "deflate"),
        (b"not gzip", "gzip"),
        (gzip.compress(b"cut short")[:-6], "gzip"),
        (gzip.compress(b"a") + b"trailing", "gzip"),
        (b"whatever", "br"),
    ],
)
def test_oversized_or_unreadable_body_is_refused(body: bytes, encoding: str | None) -> None:
    assert failure(respond(body, encoding)).category is ErrorCategory.FORMAT_CHANGED


@pytest.mark.parametrize(
    "body, encoding",
    [(gzip.compress(b"bills"), "gzip"), (zlib.compress(b"bills"), "deflate"), (b"", "gzip")],
)
def test_compressed_body_is_decoded(body: bytes, encoding: str) -> None:
    assert get(respond(body, encoding)).content == (b"bills" if body else b"")


class Endless(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.sent = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            self.sent += 65536
            yield bytes(65536)

    async def aclose(self) -> None:
        self.closed = True


def test_reading_stops_at_the_limit_also_for_a_redirect() -> None:
    stream = Endless()
    failure(Recorder(lambda r: httpx.Response(302, headers={"location": "/x"}, stream=stream)))
    assert stream.sent <= BODY_LIMIT + 65536
    assert stream.closed


def call(handler: Handler, **kwargs: Any) -> httpx.Response:
    async def run() -> httpx.Response:
        async with restricted_client(HOSTS, transport=httpx.MockTransport(handler)) as client:
            return await send(client, "GET", URL + "?token=s3cret", **kwargs)

    return asyncio.run(run())


@pytest.mark.parametrize(
    "status, category",
    [
        (429, ErrorCategory.RATE_LIMITED),
        (408, ErrorCategory.PROVIDER_UNAVAILABLE),
        (500, ErrorCategory.PROVIDER_UNAVAILABLE),
        (503, ErrorCategory.PROVIDER_UNAVAILABLE),
        (400, ErrorCategory.FORMAT_CHANGED),
        (404, ErrorCategory.FORMAT_CHANGED),
        (304, ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_status_codes(status: int, category: ErrorCategory) -> None:
    with pytest.raises(ConnectorError) as caught:
        call(lambda request: httpx.Response(status, content=b"private"))
    assert caught.value.category is category


@pytest.mark.parametrize("status", [200, 204, 401, 403])
def test_status_left_to_the_connector(status: int) -> None:
    assert call(lambda request: httpx.Response(status)).status_code == status


@pytest.mark.parametrize(
    "error, category",
    [
        (httpx.ConnectTimeout, ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.ConnectError, ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.RemoteProtocolError, ErrorCategory.PROVIDER_UNAVAILABLE),
        (httpx.DecodingError, ErrorCategory.FORMAT_CHANGED),
    ],
)
def test_httpx_errors(error: type[httpx.RequestError], category: ErrorCategory) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error(f"failed for {request.url}", request=request)

    with pytest.raises(ConnectorError) as caught:
        call(handler)
    assert caught.value.category is category
    # The underlying message, which quotes the URL, is gone.
    assert "failed for" not in "".join(traceback.format_exception(caught.value))


def test_parse_json() -> None:
    assert parse_json(httpx.Response(200, json={"a": 1})) == {"a": 1}
    assert parse_json(httpx.Response(200, content=b"null")) is None


@pytest.mark.parametrize(
    "body",
    [b'{"private": 1, "private": 1}', b'[{"a": {"unpaid": "private", "unpaid": 0}}]'],
    ids=["top", "nested"],
)
def test_parse_json_refuses_a_key_named_twice(body: bytes) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse_json(httpx.Response(200, content=body))
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "private" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("body", [b"<html>private</html>", b"\xff\xfeprivate", b""])
def test_parse_json_leaves_the_content_out(body: bytes) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse_json(httpx.Response(200, content=body))
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "private" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "error",
    [ConnectorError(ErrorCategory.BLOCKED, "blocked"), SessionExpired()],
    ids=["connector", "expired"],
)
def test_errors_never_carry_a_cause_or_context(error: Exception) -> None:
    def wrap() -> None:
        try:
            raise KeyError("private")
        except KeyError as cause:
            raise error from cause

    with pytest.raises(type(error)) as caught:
        wrap()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "private" not in "".join(traceback.format_exception(caught.value))


def test_error_detail_must_be_a_key() -> None:
    with pytest.raises(ValueError) as caught:
        ConnectorError(ErrorCategory.BLOCKED, "https://x.test/?token=s3cret")
    assert "s3cret" not in str(caught.value)


class RealHostConnector(SimulatedConnector):
    """Offers a transport although its host is a real one."""

    def __init__(self) -> None:
        super().__init__()
        self.manifest = type(self.manifest)(
            id="real", name="Real", hosts=frozenset({"ppcenergy.ro"}), fields=self.manifest.fields
        )

    @property
    def transport(self) -> httpx.AsyncBaseTransport:
        raise AssertionError("a real host must keep the real transport")


def test_only_invalid_hosts_may_bring_their_own_transport() -> None:
    async def run() -> int:
        async with client_for(SimulatedConnector()) as client:
            url = "https://simulated.invalid/login"
            return (await client.post(url, json={"scenario": "normal"})).status_code

    assert asyncio.run(run()) == 200
    asyncio.run(client_for(RealHostConnector()).aclose())


def test_tls_is_verified() -> None:
    guard = restricted_client(HOSTS)._transport
    assert isinstance(guard, _Guard)
    transport = guard._inner
    assert isinstance(transport, httpx.AsyncHTTPTransport)
    context = transport._pool._ssl_context
    assert context is not None
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname


def test_only_gzip_is_advertised() -> None:
    recorder = Recorder()
    get(recorder)
    assert recorder.seen[0].headers["accept-encoding"] == "gzip"


def test_header_that_cannot_be_encoded() -> None:
    async def run() -> None:
        async with restricted_client(HOSTS, transport=httpx.MockTransport(Recorder())) as client:
            await send(client, "GET", URL, headers={"x-token": "s3cret\u0219"})

    with pytest.raises(ConnectorError) as caught:
        asyncio.run(run())
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "s3cret" not in "".join(map(str, caught.value.args))
    assert caught.value.__context__ is None


@pytest.mark.parametrize("status", [302, 307])
def test_redirects_can_be_turned_off(status: int) -> None:
    recorder = Recorder(lambda r: httpx.Response(status, headers={"location": "/next?code=1"}))

    async def run() -> httpx.Response:
        async with restricted_client(HOSTS, transport=httpx.MockTransport(recorder)) as client:
            return await send(client, "GET", URL, follow_redirects=False)

    assert asyncio.run(run()).headers["location"] == "/next?code=1"
    assert len(recorder.seen) == 1


@pytest.mark.parametrize("status, method, body", [(302, "GET", b""), (307, "POST", b"pw=s3cret")])
def test_what_a_redirect_carries_to_another_allowed_host(
    status: int, method: str, body: bytes
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.test":
            headers = {"location": "https://b.test/", "set-cookie": "sid=s3cret; Secure"}
            return httpx.Response(status, headers=headers)
        return httpx.Response(200)

    recorder = Recorder(handler)

    async def run() -> None:
        transport = httpx.MockTransport(recorder)
        hosts = frozenset({"a.test", "b.test"})
        async with restricted_client(hosts, transport=transport) as client:
            headers = {"authorization": "Bearer s3cret", "x-token": "s3cret"}
            await send(client, "POST", "https://a.test/", headers=headers, data={"pw": "s3cret"})

    asyncio.run(run())
    other = recorder.seen[1]
    # Dropped by httpx: the Authorization header and the first host's cookie.
    assert "authorization" not in other.headers
    assert "cookie" not in other.headers
    # Passed on: other headers, and with a 307 the body.
    assert other.headers["x-token"] == "s3cret"
    assert (other.method, other.content) == (method, body)


def test_content_is_sent_as_it_is() -> None:
    recorder = Recorder()
    call(recorder, content=b"<a/>")
    assert recorder.seen[0].content == b"<a/>"


def test_accepted_status_is_returned() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"<fault/>")

    with pytest.raises(ConnectorError) as caught:
        call(handler)
    assert caught.value.category is ErrorCategory.PROVIDER_UNAVAILABLE
    assert call(handler, accept_status={500}).content == b"<fault/>"
    with pytest.raises(ConnectorError):
        call(handler, accept_status={502})


def test_parse_json_reads_fractions_as_decimals() -> None:
    value = parse_json(httpx.Response(200, content=b'{"a": 1.10, "b": 2}'))
    assert value == {"a": Decimal("1.10"), "b": 2}
    assert isinstance(value["a"], Decimal)
    assert str(value["a"]) == "1.10"
    assert isinstance(value["b"], int)


@pytest.mark.parametrize(
    "body",
    [
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b'{"a": 1e999999999999999999999}',
        b"[" * 100_000,
    ],
    ids=["nan", "infinity", "minus infinity", "huge exponent", "too deep"],
)
def test_parse_json_refuses_what_is_no_amount(body: bytes) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse_json(httpx.Response(200, content=body))
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED


def page(status: int, body: str, content_type: str = "text/html") -> Handler:
    headers = {"content-type": content_type}
    return lambda request: httpx.Response(status, headers=headers, content=body.encode())


def blocked(handler: Handler, **kwargs: Any) -> None:
    with pytest.raises(ConnectorError) as caught:
        call(handler, **kwargs)
    assert caught.value.category is ErrorCategory.BLOCKED
    assert "private" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("status", [200, 403])
@pytest.mark.parametrize("mark", ["Incapsula", "imperva", "CAPTCHA", "cf-chl"])
def test_bot_page(mark: str, status: int) -> None:
    blocked(page(status, f"<html><body>private {mark}</body></html>"))


@pytest.mark.parametrize(
    "body, content_type",
    [
        ("\ufeff <!-- a --><!DOCTYPE html><p>captcha</p>", "application/json"),
        ("<?xml version='1.0'?><html>captcha</html>", "text/xml"),
        ("<head><script src='/_Incapsula_Resource'></script></head>", "text/html"),
        ('{"incidentId": "private"}', "application/json"),
        ('{"INCIDENTID": 1}', "text/html"),
    ],
    ids=["labelled json", "xhtml", "no html tag", "incident", "incident, other case"],
)
def test_bot_answer_is_judged_by_content(body: str, content_type: str) -> None:
    blocked(page(200, body, content_type))


def test_bot_page_with_an_accepted_status() -> None:
    blocked(page(500, "<html>captcha</html>"), accept_status={500})


def test_bot_page_that_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/x"}, html="<html>captcha</html>")

    blocked(handler, follow_redirects=False)


@pytest.mark.parametrize(
    "body, content_type",
    [
        ('{"note": "captcha imperva incapsula cf-chl"}', "application/json"),
        ('{"note": "captcha"}', "text/html"),
        ('{"note": "incidentId"}', "application/json"),
        ('{"data": [{"incidentId": 1}]}', "application/json"),
        ('["incidentId"]', "application/json"),
        ("<soap:Envelope>captcha imperva</soap:Envelope>", "text/html"),
        ('<?xml version="1.0"?><Envelope>captcha</Envelope>', "text/xml"),
        ("<html><body>Maintenance</body></html>", "text/html"),
        ("captcha", "text/plain"),
    ],
)
def test_no_bot_page(body: str, content_type: str) -> None:
    assert call(page(200, body, content_type)).content == body.encode()


def test_judging_a_page_takes_no_time() -> None:
    script = """
import httpx
from bill_collector.connectors.http import _is_bot_page

for body in ("<!---->" * 50_000 + "x", "<!-- a -- > b -->" * 50_000 + "<html>captcha"):
    response = httpx.Response(200, headers={"content-type": "text/html"}, content=body.encode())
    _is_bot_page(response)
"""
    # In its own process: a pattern that backtracks cannot be interrupted from here.
    subprocess.run([sys.executable, "-c", script], check=True, timeout=5)


@pytest.mark.parametrize(
    "body",
    ['{"incidentId": "1", "a": NaN}', '{"a": Infinity, "IncidentID": 1}'],
    ids=["nan", "infinity"],
)
def test_incident_beside_what_is_no_number(body: str) -> None:
    blocked(page(200, body, "application/json"))


@pytest.mark.parametrize(
    "body",
    [
        '{"a": NaN, "note": "captcha"}',
        '\ufeff  {"a": -Infinity, "note": "captcha"}',
        '{"note": "captcha"',
        '\n [ "captcha", ',
        "[" * 100_000 + '"captcha"',
    ],
    ids=["nan", "bom", "broken object", "broken list", "too deep"],
)
def test_what_starts_like_json_is_no_page(body: str) -> None:
    assert call(page(200, body)).content == body.encode()


@pytest.mark.parametrize(
    "body",
    [
        "<head></head>captcha",
        "<BODY>captcha</BODY>",
        "<!-- a -->\n<Script src='/_Incapsula_Resource'></Script>",
        "<?xml version='1.0'?><body class='x'>captcha</body>",
    ],
    ids=["head", "body", "script", "after prolog"],
)
def test_bot_page_without_html_tag_or_label(body: str) -> None:
    blocked(page(200, body, ""))


@pytest.mark.parametrize(
    "body",
    [
        "<header>captcha</header>",
        "<bodyParts>captcha</bodyParts>",
        "<body-list>captcha</body-list>",
        "<soap:Envelope><soap:Body>captcha</soap:Body></soap:Envelope>",
        "<answer><script>captcha</script></answer>",
    ],
)
def test_xml_is_no_page(body: str) -> None:
    assert call(page(200, body, "text/xml")).content == body.encode()


# A page that the step expects may mention a captcha


SIGN_IN = (
    "<!DOCTYPE html><html><head><script src='https://www.google.com/recaptcha/api.js'></script>"
    "</head><body><form id='login'></form></body></html>"
)
CHALLENGE = "<!DOCTYPE html><html><body>Please solve the captcha</body></html>"


def is_sign_in(text: str) -> bool:
    return bool(parse(text).find_all("form", id="login"))


def recognising(
    status: int, body: str, own_page: Callable[[str], bool] | None, **options: Any
) -> httpx.Response:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, html=body)

    async def run() -> httpx.Response:
        async with restricted_client(HOSTS, transport=httpx.MockTransport(handler)) as client:
            return await send(client, "GET", URL, own_page=own_page, **options)

    return asyncio.run(run())


def refused(
    status: int, body: str, own_page: Callable[[str], bool] | None, **options: Any
) -> ErrorCategory:
    with pytest.raises(ConnectorError) as caught:
        recognising(status, body, own_page, **options)
    return caught.value.category


@pytest.mark.parametrize("mark", ["", "incapsula", "Imperva", "cf-chl"])
def test_the_expected_page_is_accepted_with_a_mark_of_bot_protection(mark: str) -> None:
    body = SIGN_IN.replace("</form>", f"{mark}</form>")
    assert recognising(200, body, is_sign_in).text == body


@pytest.mark.parametrize("own_page", [None, is_sign_in, lambda text: False])
def test_any_other_page_with_a_captcha_is_blocked(
    own_page: Callable[[str], bool] | None,
) -> None:
    assert refused(200, CHALLENGE, own_page) is ErrorCategory.BLOCKED


def test_the_login_page_is_blocked_without_a_judge() -> None:
    assert refused(200, SIGN_IN, None) is ErrorCategory.BLOCKED


def test_a_page_that_cannot_be_read_is_not_recognised() -> None:
    deep = "<html><body>captcha" + "<div>" * 1000
    assert refused(200, deep, is_sign_in) is ErrorCategory.BLOCKED


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, ErrorCategory.BLOCKED),
        (403, ErrorCategory.BLOCKED),
        (429, ErrorCategory.BLOCKED),
        (503, ErrorCategory.BLOCKED),
    ],
)
def test_a_marked_page_with_a_refusing_status_is_refused_as_before(
    status: int, category: ErrorCategory
) -> None:
    assert refused(status, SIGN_IN, is_sign_in) is category
    assert refused(status, SIGN_IN, is_sign_in, accept_status={status}) is category


@pytest.mark.parametrize(
    ("status", "category"),
    [(429, ErrorCategory.RATE_LIMITED), (502, ErrorCategory.PROVIDER_UNAVAILABLE)],
)
def test_the_judge_does_not_change_what_a_status_means(
    status: int, category: ErrorCategory
) -> None:
    body = "<html><body><form id='login'></form></body></html>"
    assert refused(status, body, is_sign_in) is category


def test_the_expected_page_may_come_with_an_accepted_status() -> None:
    assert recognising(400, SIGN_IN, is_sign_in, accept_status={400}).status_code == 400


def test_a_refusal_in_json_is_not_a_page_to_be_judged() -> None:
    assert refused(200, '{"incidentId": "1"}', lambda text: True) is ErrorCategory.BLOCKED


def test_the_judge_is_asked_only_about_a_marked_page() -> None:
    asked: list[str] = []

    def judge(text: str) -> bool:
        asked.append(text)
        return True

    recognising(200, "<html><body>Bills</body></html>", judge)
    assert asked == []
    recognising(200, "\ufeff" + CHALLENGE, judge)
    assert asked == [CHALLENGE]
