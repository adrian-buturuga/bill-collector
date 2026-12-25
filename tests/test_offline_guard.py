"""No test sends a request off this machine; see conftest.py."""

import asyncio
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


def test_undoing_its_patches_does_not_remove_the_guard(
    monkeypatch: pytest.MonkeyPatch, off_machine: list[str]
) -> None:
    monkeypatch.undo()
    with httpx.Client(trust_env=False) as client, pytest.raises(AssertionError):
        client.get(ELSEWHERE)
    assert off_machine == ["provider.invalid"]
    off_machine.clear()


def inner(pytester: pytest.Pytester, test: str) -> pytest.RunResult:
    """Run a test file under these tests' conftest, in a process of its own."""
    pytester.makeconftest((Path(__file__).parent / "conftest.py").read_text("utf-8"))
    pytester.makepyfile(
        "import asyncio, contextlib, httpx, pytest\n"
        "def ask():\n"
        "    with contextlib.suppress(Exception):\n"
        f"        httpx.Client(trust_env=False).get({ELSEWHERE!r})\n" + test
    )
    return pytester.runpytest_subprocess("-p", "no:cacheprovider")


@pytest.mark.parametrize(
    "careless",
    [
        "def test_careless():\n    ask()\n",
        "def test_careless():\n"
        "    with contextlib.suppress(Exception):\n"
        f"        asyncio.run(httpx.AsyncClient(trust_env=False).get({ELSEWHERE!r}))\n",
        "@pytest.fixture(scope='module')\n"
        "def early():\n    ask()\n"
        "def test_careless(early):\n    pass\n",
        "@pytest.fixture(scope='session')\n"
        "def early():\n    ask()\n"
        "def test_careless(early):\n    pass\n",
    ],
    ids=["sync", "async", "module fixture", "session fixture"],
)
def test_a_swallowed_attempt_still_fails_the_test(pytester: pytest.Pytester, careless: str) -> None:
    result = inner(pytester, careless)
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*left this machine*provider.invalid*"])


def test_an_attempt_after_the_last_test_fails_the_run(pytester: pytest.Pytester) -> None:
    result = inner(
        pytester,
        "@pytest.fixture(scope='session')\n"
        "def late():\n    yield\n    ask()\n"
        "def test_careless(late):\n    pass\n",
    )
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*left this machine*provider.invalid*"])


def test_started_programs_are_offered_no_real_provider() -> None:
    # Without env=, as careless code would: Windows does not hand on an empty variable.
    code = (
        "from bill_collector.connectors import registry\n"
        "registry.REAL['example'] = lambda: None\n"
        "from bill_collector.config import Settings\n"
        "print(sorted(Settings().providers))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=30
    )
    assert done.stdout.strip() == "[]"
