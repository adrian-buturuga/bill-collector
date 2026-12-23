"""What a visitor can do to the real server without ever finishing a request."""

import asyncio
import io
import logging
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from functools import partial

import pytest
import uvicorn
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from bill_collector.config import Settings
from bill_collector.logs import configure_logging
from bill_collector.web import connections
from bill_collector.web.app import server_config

GOOD = b"GET /fine HTTP/1.1\r\nHost: localhost\r\n\r\n"
FORM = b"POST /form HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\n\r\n"
PATIENCE = 0.5

type Connect = Callable[[], socket.socket]


@pytest.fixture
def ended() -> threading.Event:
    """Set when the endless answer has come to an end."""
    return threading.Event()


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch, ended: threading.Event) -> Iterator[Connect]:
    """The server as it is configured for real, only less patient."""
    monkeypatch.setattr(connections, "PATIENCE", PATIENCE)
    monkeypatch.setattr(connections, "MOST", 5)
    app = FastAPI()

    async def fine() -> Response:
        return PlainTextResponse("fine")

    async def slow() -> Response:
        await asyncio.sleep(3 * PATIENCE)
        return PlainTextResponse("fine")

    async def endless() -> Response:
        async def parts() -> AsyncIterator[bytes]:
            try:
                while True:
                    yield b"x" * 65536
                    # Uvicorn no longer waits for anything once the visitor is gone.
                    await asyncio.sleep(0)
            finally:
                ended.set()

        return StreamingResponse(parts())

    async def form(request: Request) -> Response:
        return PlainTextResponse(str(len(await request.body())))

    app.add_api_route("/fine", fine)
    app.add_api_route("/slow", slow)
    app.add_api_route("/endless", endless)
    app.add_api_route("/form", form, methods=["POST"])
    server = uvicorn.Server(server_config(app, Settings(port=0)))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        address = server.servers[0].sockets[0].getsockname()
        yield partial(socket.create_connection, address, timeout=10)
    finally:
        server.should_exit = True
        thread.join(10)
    assert not thread.is_alive()


def received(client: socket.socket) -> bytes:
    """Everything until the server closes the connection."""
    parts = []
    try:
        while part := client.recv(65536):
            parts.append(part)
    except ConnectionError:
        pass
    return b"".join(parts)


@pytest.mark.parametrize(
    "start", [b"", b"G", GOOD[:-2], FORM, FORM + b"half"], ids=lambda start: start[-9:]
)
def test_a_request_that_does_not_end_is_given_up(connect: Connect, start: bytes) -> None:
    with closing(connect()) as client:
        client.sendall(start)
        assert received(client) == b""


def test_a_few_bytes_now_and_then_do_not_help(connect: Connect) -> None:
    began = time.monotonic()
    with closing(connect()) as client, pytest.raises(ConnectionError):
        client.sendall(FORM)
        while time.monotonic() < began + 20 * PATIENCE:
            client.sendall(b"x")
            time.sleep(PATIENCE / 5)
    assert time.monotonic() < began + 10 * PATIENCE


def test_the_next_request_on_a_connection_is_limited_too(connect: Connect) -> None:
    with closing(connect()) as client:
        client.sendall(GOOD)
        answer = b""
        while not answer.endswith(b"fine"):
            answer += client.recv(65536)
        client.sendall(b"G")
        assert received(client) == b""


def test_a_slow_answer_of_ours_is_waited_for(connect: Connect) -> None:
    with closing(connect()) as client:
        client.sendall(GOOD.replace(b"/fine", b"/slow"))
        assert client.recv(65536).startswith(b"HTTP/1.1 200")


def test_an_answer_that_is_not_read_is_given_up(connect: Connect, ended: threading.Event) -> None:
    with closing(connect()) as client:
        client.sendall(GOOD.replace(b"/fine", b"/endless"))
        assert ended.wait(10 * PATIENCE)


def test_there_is_a_limit_and_it_is_not_for_ever(connect: Connect) -> None:
    waiting = [connect() for _ in range(5)]
    try:
        with closing(connect()) as one_too_many:
            one_too_many.settimeout(PATIENCE / 2)
            assert received(one_too_many) == b""
        time.sleep(2 * PATIENCE)
        with closing(connect()) as client:
            client.sendall(GOOD)
            assert client.recv(65536).startswith(b"HTTP/1.1 200")
    finally:
        for client in waiting:
            client.close()


@pytest.mark.parametrize(
    "request_text",
    [
        GOOD.replace(b"\r\n\r\n", b"\r\nConnection: upgrade\r\nUpgrade: x\r\n\r\n"),
        GOOD.replace(b"localhost", b"other.example").replace(
            b"\r\n\r\n",
            b"\r\nOrigin: https://other.example\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA==\r\n\r\n",
        ),
        b"\x00\r\n\r\n",
    ],
    ids=["upgrade", "websocket", "malformed"],
)
def test_strangers_cannot_fill_the_log(connect: Connect, request_text: bytes) -> None:
    root, stream = logging.getLogger(), io.StringIO()
    before = (root.level, list(root.handlers))
    configure_logging(stream=stream)
    try:
        for _ in range(100):
            with closing(connect()) as client:
                client.sendall(request_text)
                client.shutdown(socket.SHUT_WR)
                assert received(client).startswith(b"HTTP/1.1 ")
    finally:
        root.setLevel(before[0])
        root.handlers = before[1]
    lines = stream.getvalue().splitlines()
    # It must still be possible to see that it happened.
    assert 0 < len(lines) <= 20
    assert any("left out" in line for line in lines)
