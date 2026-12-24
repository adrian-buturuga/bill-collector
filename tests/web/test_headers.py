import asyncio
import http.client
import io
import json
import logging
import mimetypes
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from website import LOCAL, NOW, RIGHT, Site, csrf_in, open_site
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.types import Message

from bill_collector.config import Settings
from bill_collector.logs import configure_logging
from bill_collector.web.app import create_app, server_config

POLICY = (
    "default-src 'self'; frame-ancestors 'none'; form-action 'self'; "
    "base-uri 'none'; object-src 'none'"
)
HTTPS = "https://bills.example"
PROXY = "192.0.2.1"
LIMIT = 64 * 1024


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


@pytest.fixture
def https_site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path, public_url=HTTPS, trusted_proxies=[PROXY]) as site:
        yield site


def add_probe(app: FastAPI) -> None:
    """Routes that show what the application sees, or fail."""

    async def seen(request: Request) -> dict[str, object]:
        client = request.client.host if request.client else None
        forwarding = [n for n in request.headers if "forwarded" in n]
        return {"client": client, "scheme": request.url.scheme, "headers": forwarding}

    async def fail() -> None:
        raise RuntimeError("secret detail")

    async def number(value: int) -> int:
        return value

    app.add_api_route("/number", number)
    app.add_api_route("/seen", seen)
    app.add_api_route("/fail", fail)


# Headers


def test_every_kind_of_response_has_the_headers(https_site: Site) -> None:
    add_probe(https_site.app)
    browser = https_site.browser(HTTPS)
    signed_in = https_site.browser(HTTPS)
    signed_in.sign_in()
    answers = {
        "page": (200, signed_in.get("/")),
        "form": (200, browser.get("/signin")),
        "health": (200, browser.get("/healthz")),
        "static": (200, browser.get("/static/app.css")),
        "redirect": (303, browser.get("/")),
        "unknown host": (400, browser.get("/", headers={"host": "evil.example"})),
        "signed out": (401, browser.post("/signout")),
        "no form token": (403, signed_in.post("/signout")),
        "cross-site": (403, browser.send("POST", "/signin", headers={"origin": "http://x"})),
        "not found": (404, browser.get("/nothing")),
        "no such file": (404, browser.get("/static/nothing")),
        "wrong method": (405, browser.post("/healthz")),
        "too large": (413, browser.post("/signin", password="x" * LIMIT)),
        "not a form": (415, browser.send("POST", "/signin", json={})),
        "invalid input": (422, browser.get("/number?value=x")),
        "server error": (500, browser.get("/fail")),
    }
    etag = answers["static"][1].headers["etag"]
    unchanged = browser.get("/static/app.css", headers={"if-none-match": etag})
    answers["unchanged file"] = (304, unchanged)
    for name, (status, answer) in answers.items():
        assert answer.status_code == status, name
        headers = answer.headers
        assert headers.get_list("content-security-policy") == [POLICY], name
        assert headers["x-content-type-options"] == "nosniff", name
        assert headers["referrer-policy"] == "no-referrer", name
        assert headers["strict-transport-security"] == "max-age=31536000", name
        is_file = name in ("static", "unchanged file")
        assert headers["cache-control"] == ("no-cache" if is_file else "no-store"), name


def test_hsts_is_only_sent_with_https(site: Site) -> None:
    assert "strict-transport-security" not in site.browser().get("/signin").headers


def test_pages_use_nothing_the_policy_forbids(site: Site) -> None:
    browser = site.browser()
    browser.sign_in()
    for page in (browser.get("/"), site.browser().get("/signin"), browser.get("/nothing")):
        assert not re.search(
            r"<script(?! src=\"/static/)|<style|\sstyle=|\son\w+=|https?://", page.text
        )
        # Without this, browsers would send "Origin: null" with our own forms.
        assert '<meta name="referrer" content="same-origin">' in page.text


def test_static_files_have_their_type_whatever_the_machine_says(
    monkeypatch: pytest.MonkeyPatch, site: Site
) -> None:
    # On Windows the types come from the registry, which other programs change.
    monkeypatch.setitem(mimetypes.types_map, ".css", "text/plain")
    app = site.start()
    site.app = app
    assert site.browser().get("/static/app.css").headers["content-type"].startswith("text/css")


@pytest.mark.parametrize(
    ("public_url", "secure"), [("http://127.0.0.1:8080", False), (HTTPS, True)]
)
def test_cookie_attributes(tmp_path: Path, public_url: str, secure: bool) -> None:
    with open_site(tmp_path, public_url=public_url) as site:
        browser = site.browser(public_url)
        page = browser.get("/signin?lang=ro")
        answer = browser.post("/signin", csrf_token=csrf_in(page), password=RIGHT)
        prefix = "__Host-" if secure else ""
        cookies = page.headers.get_list("set-cookie") + answer.headers.get_list("set-cookie")
        names = [cookie.partition("=")[0] for cookie in cookies]
        assert names == [
            f"{prefix}bill_collector_{purpose}"
            for purpose in ("language", "form", "session", "known_browser", "form")
        ]
        for cookie in cookies:
            attributes = {part.strip().lower() for part in cookie.split(";")[1:]}
            assert {"httponly", "samesite=strict", "path=/"} <= attributes
            assert ("secure" in attributes) is secure
            assert not any(attribute.startswith("domain") for attribute in attributes)
        assert "Max-Age=604800" in cookies[2]
        assert "Max-Age=15552000" in cookies[3]
        assert browser.get("/").status_code == 200


# Requests from elsewhere


@pytest.mark.parametrize(
    "host",
    ["evil.example", "localhost.evil.example", "", "127.0.0.1@evil.example", "127.0.0.1:x", "*"],
)
def test_an_unknown_host_is_refused(site: Site, host: str) -> None:
    for path in ("/", "/healthz", "/static/app.css"):
        assert site.browser().get(path, headers={"host": host}).status_code == 400


def test_two_hosts_are_refused(site: Site) -> None:
    headers = [("host", "127.0.0.1"), ("host", "evil.example")]
    assert site.browser().get("/healthz", headers=headers).status_code == 400


def test_known_hosts_are_accepted(tmp_path: Path) -> None:
    with open_site(tmp_path, public_url=HTTPS, allowed_hosts=["Bills.LAN", "::1"]) as site:
        for host in ("bills.example", "bills.lan:8080", "BILLS.lan", "[::1]:8080"):
            assert site.browser().get("/healthz", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    ("headers", "accepted"),
    [
        ({}, True),
        ({"origin": LOCAL}, True),
        ({"origin": "http://localhost:8080"}, True),
        ({"origin": "http://127.0.0.1:9000"}, False),
        ({"origin": "https://127.0.0.1:8080"}, False),
        ({"origin": "http://evil.example"}, False),
        ({"origin": "http://evil.example", "sec-fetch-site": "same-origin"}, False),
        ({"origin": ""}, False),
        ({"origin": "null"}, False),
        ({"origin": "null", "sec-fetch-site": "cross-site"}, False),
        ({"origin": "null", "sec-fetch-site": "same-origin"}, True),
        ({"sec-fetch-site": "same-origin"}, True),
        ({"sec-fetch-site": "same-site"}, False),
        ({"sec-fetch-site": "cross-site"}, False),
    ],
)
def test_changes_must_come_from_our_own_pages(
    site: Site, headers: dict[str, str], accepted: bool
) -> None:
    browser = site.browser()
    form = {"csrf_token": csrf_in(browser.get("/signin")), "password": RIGHT}
    answer = browser.send("POST", "/signin", data=form, headers=headers)
    assert answer.status_code == (303 if accepted else 403)
    assert (browser.cookie("session") is not None) is accepted


@pytest.mark.parametrize(
    ("url", "origin", "accepted"),
    [
        # The proxy may pass on the visitor's Host header or its own.
        (HTTPS, HTTPS, True),
        ("http://bills.example", HTTPS, True),
        ("http://127.0.0.1:8080", HTTPS, True),
        ("http://127.0.0.1:8080", LOCAL, True),
        ("http://bills.example", "http://bills.example", False),
    ],
)
def test_origins_behind_a_proxy(https_site: Site, url: str, origin: str, accepted: bool) -> None:
    answer = https_site.browser(url).send("POST", "/signin", headers={"origin": origin})
    expired = "expired" in answer.text
    assert answer.status_code == 403 and expired is accepted


@pytest.mark.parametrize(
    ("peer", "forwarded", "client"),
    [
        ("192.0.2.7", "198.51.100.9", "192.0.2.7"),
        (PROXY, "198.51.100.9", "198.51.100.9"),
        (f"::ffff:{PROXY}", "198.51.100.9", "198.51.100.9"),
        (PROXY, "203.0.113.5, 198.51.100.9", "198.51.100.9"),
        (PROXY, "203.0.113.5, 198.51.100.9, 10.1.2.3", "198.51.100.9"),
        (PROXY, "198.51.100.9:4711, [2001:db8::1]:80", "2001:db8::1"),
        (PROXY, "198.51.100.9, nonsense", PROXY),
        (PROXY, "10.1.2.3", "10.1.2.3"),
        (PROXY, "", PROXY),
    ],
)
def test_forwarding_headers_only_count_from_trusted_proxies(
    tmp_path: Path, peer: str, forwarded: str, client: str
) -> None:
    with open_site(tmp_path, trusted_proxies=[PROXY, "10.0.0.0/8"]) as site:
        add_probe(site.app)
        headers = {
            "x-forwarded-for": forwarded,
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.example",
            "forwarded": "for=203.0.113.5",
        }
        seen = site.browser(peer=peer).get("/seen", headers=headers).json()
        scheme = "http" if peer == "192.0.2.7" else "https"
        assert seen == {"client": client, "scheme": scheme, "headers": []}


@pytest.mark.parametrize(
    ("values", "scheme"),
    [
        (["https, http"], "http"),
        (["http, https"], "https"),
        (["http", "https"], "https"),
        (["https, ftp"], "http"),
    ],
)
def test_the_scheme_is_what_the_nearest_proxy_says(
    tmp_path: Path, values: list[str], scheme: str
) -> None:
    with open_site(tmp_path, trusted_proxies=[PROXY]) as site:
        add_probe(site.app)
        headers = [("x-forwarded-proto", value) for value in values]
        seen = site.browser(peer=PROXY).get("/seen", headers=headers).json()
        assert seen["scheme"] == scheme


@pytest.mark.parametrize("second", [LOCAL, "http://evil.example"])
def test_two_origins_are_refused(site: Site, second: str) -> None:
    browser = site.browser()
    form = {"csrf_token": csrf_in(browser.get("/signin")), "password": RIGHT}
    headers = [("origin", LOCAL), ("origin", second)]
    assert browser.send("POST", "/signin", data=form, headers=headers).status_code == 403


def test_a_trailing_slash_does_not_redirect(site: Site) -> None:
    assert site.browser().get("/signin/").status_code == 404


# Errors and limits


def test_a_server_error_shows_and_logs_no_details(site: Site) -> None:
    add_probe(site.app)
    stream = io.StringIO()
    root = logging.getLogger()
    handlers, level = root.handlers, root.level
    configure_logging(stream=stream)
    try:
        answer = site.browser().get("/fail")
    finally:
        root.handlers, root.level = handlers, level
    assert answer.status_code == 500 and "<h1>" in answer.text
    assert "RuntimeError" in stream.getvalue()
    for text in (answer.text, stream.getvalue()):
        assert "secret detail" not in text
    assert "RuntimeError" not in answer.text


def test_other_errors_do_not_repeat_the_input(site: Site) -> None:
    browser = site.browser()
    assert "probe" not in browser.get("/<b>probe").text
    # The link to the other language repeats the query, as text.
    page = browser.get("/signin", params={"next": '"><b>probe'}).text
    assert "probe" in page and "<b>" not in page


@pytest.mark.parametrize("chunked", [False, True])
def test_the_body_is_limited(site: Site, chunked: bool) -> None:
    browser = site.browser()
    start = f"csrf_token={csrf_in(browser.get('/signin'))}&password=".encode()

    def post(size: int) -> int:
        body = start + b"x" * (size - len(start))

        async def chunks() -> AsyncIterator[bytes]:
            for position in range(0, size, 1000):
                yield body[position : position + 1000]

        headers = {"content-type": "application/x-www-form-urlencoded"}
        content = chunks() if chunked else body
        return browser.send("POST", "/signin", content=content, headers=headers).status_code

    assert post(LIMIT) == 401
    assert post(LIMIT + 1) == 413


def exchange(app: FastAPI, scope: dict[str, Any], *incoming: Message) -> list[Message]:
    """What the application sends for messages no HTTP client would produce."""
    waiting, sent = list(incoming), []

    async def receive() -> Message:
        return waiting.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(
        app({"path": "/signin", "headers": [(b"host", b"localhost")], **scope}, receive, send)
    )
    return sent


def test_a_visitor_who_leaves_early_is_not_an_error(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    scope = {"type": "http", "method": "POST", "scheme": "http", "query_string": b""}
    part = {"type": "http.request", "body": b"csrf_token=", "more_body": True}
    assert exchange(site.app, scope, part, {"type": "http.disconnect"}) == []
    assert not caplog.records


def test_websockets_are_refused(site: Site) -> None:
    sent = exchange(site.app, {"type": "websocket"}, {"type": "websocket.connect"})
    assert [message["type"] for message in sent] == ["websocket.close"]


def test_a_failure_during_a_response_is_not_hidden(site: Site) -> None:
    async def broken() -> StreamingResponse:
        async def parts() -> AsyncIterator[bytes]:
            yield b"first"
            raise RuntimeError("late")

        return StreamingResponse(parts())

    site.app.add_api_route("/broken", broken)
    # The server closes the connection, so that the visitor sees that the page is cut off.
    with pytest.raises(RuntimeError, match="late"):
        site.browser().get("/broken")


def test_health_says_nothing_else(site: Site) -> None:
    assert site.browser().get("/healthz").json() == {"status": "ok"}


# Schema and server


def test_the_schema_is_never_served(site: Site) -> None:
    browser = site.browser()
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert browser.get(path).status_code == 404
    assert site.app.openapi()["paths"] == {}
    described = create_app(site.settings, site.app.state.services, describe=True)
    assert {"/", "/signin", "/setup", "/signout", "/healthz"} <= set(described.openapi()["paths"])
    site.app = described
    assert site.browser().get("/openapi.json").status_code == 404


def test_telemetry_cannot_be_turned_on_from_outside(
    monkeypatch: pytest.MonkeyPatch, site: Site
) -> None:
    # With an exporter installed it would send exception messages to an address set there.
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")
    app = site.start()
    assert not any(
        app._telemetry[name]
        for name in ("tracing", "metrics", "logs", "operation_spans", "auto_configure")
    )


def test_the_real_server(site: Site) -> None:
    add_probe(site.app)
    settings = Settings(data_dir=site.settings.data_dir, port=0)
    config = server_config(site.app, settings)
    assert config.log_config is None and config.host == "127.0.0.1"
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
            connection.request("GET", "/healthz")
            answer = connection.getresponse()
            assert (answer.status, answer.read()) == (200, b'{"status":"ok"}')
            assert answer.getheader("server") is None
            assert answer.getheader("content-security-policy") == POLICY
            # Uvicorn would believe this of anything on the same machine.
            forged = {"X-Forwarded-For": "203.0.113.5", "X-Forwarded-Proto": "https"}
            connection.request("GET", "/seen", headers=forged)
            seen = json.load(connection.getresponse())
            assert seen == {"client": "127.0.0.1", "scheme": "http", "headers": []}
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
            chunks = iter([b"x" * LIMIT, b"x"])
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            connection.request("POST", "/signin", chunks, headers, encode_chunked=True)
            assert connection.getresponse().status == 413
    finally:
        server.should_exit = True
        thread.join(10)
    assert not thread.is_alive() and site.now == NOW
