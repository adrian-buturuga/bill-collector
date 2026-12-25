"""The restore commands of docs/backup.md for an installation without Docker, run as written.

Those for Docker are run in tests/image.
"""

import base64
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import Vault, encode_key, generate_key

BACKUP = "backup-2026-01-31.db"
KEPT = "PATH-OF-THE-KEPT-DATABASE"
NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
WINDOWS = sys.platform == "win32"
PAGE = (Path(__file__).parents[1] / "docs" / "backup.md").read_text("utf-8")


def block(containing: str, language: str = "sh") -> str:
    """The one block of the restore section that holds this and is not for Docker."""
    section = PAGE.partition("\n## Restore\n")[2].partition("\n## ")[0]
    found = re.findall(rf"^```{language}\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
    [only] = [
        text
        for text in found
        if containing in text
        and "docker" not in text
        and ("--without-passwords" in text) == ("--without-passwords" in containing)
    ]
    return str(only)


class Place:
    """A folder of the project, from which the owner runs the commands."""

    def __init__(self, folder: Path) -> None:
        # A space and a letter that is not ASCII, as in many names of people and folders.
        self.folder = folder / "Casă nouă"
        self.folder.mkdir()
        self.data = self.folder / "some where" / "data"
        self.key = self.folder / "the.key"
        self.write_key()

    def write_key(self) -> None:
        self.key.unlink(missing_ok=True)
        self.key.touch(mode=0o600)
        self.key.write_text(encode_key(generate_key()))

    def households(self) -> list[str]:
        engine = open_database(self.data)
        try:
            return [household.name for household in Repo(engine).list_households()]
        finally:
            engine.dispose()

    def make_backup(self) -> None:
        """A backup that holds a saved password, after which the data moves on."""
        engine = open_database(self.data)
        repo = Repo(engine)
        home = repo.add_household("In the backup")
        account = repo.add_account(home.id, "simulated", "Power")
        vault = Vault(repo, self.read_key(), lambda: NOW)
        vault.store(account.id, "credentials", {"password": "invented"})
        engine.dispose()
        source = closing(sqlite3.connect(self.data / "bill-collector.db"))
        with source as database, closing(sqlite3.connect(self.folder / BACKUP)) as copy:
            database.backup(copy)
        engine = open_database(self.data)
        Repo(engine).add_household("Later")
        engine.dispose()

    def read_key(self) -> bytes:
        return base64.urlsafe_b64decode(self.key.read_text())

    def run(self, script: str) -> str:
        """Run a block, with the one change that there is no terminal to type "yes" into."""
        script = script.replace("uv run --locked --no-dev ", "")
        script = re.sub(r"bill-collector (restore|reset-credentials)", r"\g<0> --yes", script)
        file = self.folder / ("steps.ps1" if WINDOWS else "steps.sh")
        # Windows PowerShell reads a script without the mark in the old encoding of the system.
        file.write_text(script, "utf-8-sig" if WINDOWS else "utf-8")
        program = shutil.which("powershell" if WINDOWS else "sh")
        assert program is not None
        options = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
        environment = {
            **os.environ,
            "BILL_COLLECTOR_DATA_DIR": str(self.data),
            "BILL_COLLECTOR_KEY_FILE": str(self.key),
            # Where the installed command is.
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        }
        done = subprocess.run(
            [program, *(options if WINDOWS else []), str(file)],
            cwd=self.folder,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
            check=False,
        )
        # Not the exit code: PowerShell reports 0 whatever the command in it did.
        return done.stdout + done.stderr


@pytest.fixture
def place(tmp_path: Path) -> Place:
    return Place(tmp_path)


@pytest.mark.parametrize("installation", ["existing", "empty"])
def test_restore(place: Place, installation: str) -> None:
    place.make_backup()
    if installation == "empty":
        shutil.rmtree(place.data)
    said = place.run(block('bill-collector restore "backup'))
    assert "Restored." in said
    assert place.households() == ["In the backup"]


def test_back_to_the_data_from_before(place: Place) -> None:
    place.make_backup()
    place.run(block('bill-collector restore "backup'))
    [kept] = place.data.glob("bill-collector.before-restore-*.db")
    command = block(KEPT)
    assert command.count(KEPT) == 1
    assert "Restored." in place.run(command.replace(KEPT, str(kept)))
    assert place.households() == ["In the backup", "Later"]


def test_a_backup_whose_key_is_gone(place: Place) -> None:
    place.make_backup()
    place.write_key()
    said = " ".join(place.run(block('bill-collector restore "backup')).split())
    assert "does not match" in said and "Restored." not in said
    assert "Restored." in place.run(block("--without-passwords"))
    assert place.households() == ["In the backup"]
