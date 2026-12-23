import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from bill_collector.config import Settings
from bill_collector.healthcheck import is_healthy

ANYWHERE = ".".join("0000")


class Server:
    def __init__(self) -> None:
        self.status = 200
        self.asked: list[tuple[str, str | None]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                server.asked.append((self.path, self.headers["Host"]))
                self.send_response(server.status)
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_port


@pytest.fixture
def server() -> Iterator[Server]:
    server = Server()
    thread = threading.Thread(target=server.http.serve_forever)
    thread.start()
    yield server
    server.http.shutdown()
    server.http.server_close()
    thread.join()


@pytest.mark.parametrize("host", ["127.0.0.1", ANYWHERE])
def test_asks_with_a_host_that_is_always_allowed(server: Server, host: str) -> None:
    settings = Settings(
        host=host, port=server.port, public_url="https://bills.lan", allowed_hosts=["other.lan"]
    )
    assert is_healthy(settings)
    assert server.asked == [("/healthz", "bills.lan")]


def test_other_answers_are_unhealthy(server: Server) -> None:
    server.status = 400
    assert not is_healthy(Settings(port=server.port))


def test_no_answer_is_unhealthy() -> None:
    with closing(socket.socket()) as taken:
        # Bound, but nobody listens.
        taken.bind(("127.0.0.1", 0))
        assert not is_healthy(Settings(port=taken.getsockname()[1]))


@pytest.mark.parametrize(("status", "code"), [(200, 0), (503, 1), (None, 1)])
def test_exit_code(server: Server, status: int | None, code: int) -> None:
    server.status = status or 200
    port = str(server.port) if status else "not-a-port"
    done = subprocess.run(
        [sys.executable, "-m", "bill_collector.healthcheck"],
        env={**os.environ, "BILL_COLLECTOR_PORT": port},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (code, "", "")
