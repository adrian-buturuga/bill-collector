import os
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.backends import Windows
from keyring.core import load_keyring
from keyring.errors import PasswordDeleteError

# No test may reach the real keychain of the machine: this process never looks for it,
# and neither does a process started by a test. Outside a test every use fails.
NO_KEYCHAIN = "keyring.backends.fail.Keyring"
os.environ["PYTHON_KEYRING_BACKEND"] = NO_KEYCHAIN
keyring.set_keyring(load_keyring(NO_KEYCHAIN))

# No program started by a test offers a real provider: the guard below cannot reach into it.
os.environ["BILL_COLLECTOR_PROVIDERS"] = ""

_THIS_MACHINE = frozenset({"localhost", "127.0.0.1", "::1"})


@pytest.fixture(autouse=True)
def off_machine(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """No test may send an HTTP request off this machine, for example to a provider.

    Such a request is not sent, and it fails the test at its end, also if the code under test
    swallows the error. The value is the hosts that were tried.
    """
    tried: list[str] = []
    send = httpx.HTTPTransport.handle_request
    send_async = httpx.AsyncHTTPTransport.handle_async_request

    def stop(request: httpx.Request) -> None:
        if request.url.host not in _THIS_MACHINE:
            tried.append(request.url.host)
            raise AssertionError(f"a test must not ask {request.url.host}")

    def guarded(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        stop(request)
        return send(transport, request)

    async def guarded_async(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        stop(request)
        return await send_async(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async)
    yield tried
    assert not tried, f"requests that would have left this machine: {', '.join(tried)}"


class MemoryKeyring(KeyringBackend):
    priority = 5

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.entries:
            raise PasswordDeleteError(service)
        del self.entries[service, username]


@pytest.fixture(autouse=True)
def keychain() -> Iterator[dict[tuple[str, str], str]]:
    """An empty keychain for each test; the value is what is stored in it."""
    fake = MemoryKeyring()
    keyring.set_keyring(fake)
    yield fake.entries
    keyring.set_keyring(load_keyring(NO_KEYCHAIN))


class CredentialError(Exception):
    """What the Windows functions raise."""

    def __init__(self, winerror: int, funcname: str) -> None:
        super().__init__(winerror, funcname)
        self.winerror = winerror
        self.funcname = funcname


class CredentialManager:
    """The three Windows functions that keyring uses, on entries in memory."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_ENTERPRISE = 3
    error = CredentialError

    def __init__(self) -> None:
        self.entries: dict[str, tuple[str, str]] = {}
        self.touched: set[str] = set()
        # Called with the function and the entry before and after each change; may raise.
        self.before: Callable[[str, str], None] = lambda function, target: None
        self.after: Callable[[str, str], None] = lambda function, target: None

    def holding(self, text: str) -> set[str]:
        """The names of the entries with this content."""
        return {target for target, (_, password) in self.entries.items() if password == text}

    def CredRead(self, Type: int, TargetName: str) -> dict[str, Any]:
        self.touched.add(TargetName)
        self.before("CredRead", TargetName)
        if TargetName not in self.entries:
            raise CredentialError(1168, "CredRead")
        username, password = self.entries[TargetName]
        return {"UserName": username, "CredentialBlob": password.encode("utf-16-le")}

    def CredWrite(self, credential: dict[str, Any], flags: int) -> None:
        target = credential["TargetName"]
        self.touched.add(target)
        self.before("CredWrite", target)
        self.entries[target] = (credential["UserName"], credential["CredentialBlob"])
        self.after("CredWrite", target)

    def CredDelete(self, Type: int, TargetName: str) -> None:
        self.touched.add(TargetName)
        self.before("CredDelete", TargetName)
        if TargetName not in self.entries:
            raise CredentialError(1168, "CredDelete")
        del self.entries[TargetName]
        self.after("CredDelete", TargetName)


@pytest.fixture
def windows(keychain: object, monkeypatch: pytest.MonkeyPatch) -> CredentialManager:
    """keyring's own Windows backend, on any system, without the real Credential Manager."""
    manager = CredentialManager()
    monkeypatch.setattr(Windows, "win32cred", manager, raising=False)
    monkeypatch.setattr(Windows, "pywintypes", manager, raising=False)
    monkeypatch.setattr(Windows, "missing_deps", False)
    keyring.set_keyring(load_keyring("keyring.backends.Windows.WinVaultKeyring"))
    return manager
