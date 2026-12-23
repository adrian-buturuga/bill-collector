import os
from collections.abc import Iterator

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.core import load_keyring
from keyring.errors import PasswordDeleteError

# No test may reach the real keychain of the machine: this process never looks for it,
# and neither does a process started by a test. Outside a test every use fails.
NO_KEYCHAIN = "keyring.backends.fail.Keyring"
os.environ["PYTHON_KEYRING_BACKEND"] = NO_KEYCHAIN
keyring.set_keyring(load_keyring(NO_KEYCHAIN))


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
