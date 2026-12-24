"""No test sends a request off this machine; see conftest.py."""

import asyncio
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

pytest_plugins = ["pytester"]

ELSEWHERE = "http://provider.invalid/"


def test_a_request_elsewhere_is_stopped_and_noted(off_machine: list[str]) -> None:
    async def get() -> None:
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.get(ELSEWHERE)

    with pytest.raises(AssertionError, match=r"provider\.invalid"):
        asyncio.run(get())
    with httpx.Client(trust_env=False) as client, pytest.raises(AssertionError):
        client.get(ELSEWHERE)
    assert off_machine == ["provider.invalid"] * 2
    # This test meant to.
    off_machine.clear()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_this_machine_may_be_asked(host: str, off_machine: list[str]) -> None:
    # Nothing listens on port 1; what matters is that the request is let through.
    with httpx.Client(trust_env=False, timeout=0.2) as client, suppress(httpx.TransportError):
        client.get(f"http://{host}:1/")
    assert off_machine == []


@pytest.mark.parametrize("client", ["Client", "AsyncClient"])
def test_a_swallowed_attempt_still_fails_the_test(pytester: pytest.Pytester, client: str) -> None:
    pytester.makeconftest((Path(__file__).parent / "conftest.py").read_text("utf-8"))
    call = f"httpx.Client(trust_env=False).get({ELSEWHERE!r})"
    if client == "AsyncClient":
        call = f"asyncio.run(httpx.AsyncClient(trust_env=False).get({ELSEWHERE!r}))"
    pytester.makepyfile(
        "import asyncio, contextlib, httpx\n"
        "def test_careless():\n"
        "    with contextlib.suppress(Exception):\n"
        f"        {call}\n"
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*left this machine*provider.invalid*"])


def test_started_programs_are_offered_no_real_provider() -> None:
    code = "import os; print(repr(os.environ.get('BILL_COLLECTOR_PROVIDERS')))"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert done.stdout.strip() == "''"
