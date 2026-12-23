"""The restore steps of docs/backup.md, run as they are written there."""

import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from filelock import FileLock

BACKUP = "backup-2026-01-31.db"
MAIN, SHM, WAL = "bill-collector.db", "bill-collector.db-shm", "bill-collector.db-wal"
LOCK = "bill-collector.lock"
WINDOWS = sys.platform == "win32"
LANGUAGE = "powershell" if WINDOWS else "sh"
PAGE = (Path(__file__).parents[1] / "docs" / "backup.md").read_text("utf-8")


def blocks(language: str, containing: str) -> list[str]:
    section = PAGE.partition("\n## Restore\n")[2].partition("\n## ")[0]
    found: list[str] = re.findall(rf"^```{language}\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
    return [block for block in found if containing in block]


class Place:
    """A data folder, and a folder with a backup from which the steps are run."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder / "here"
        self.folder.mkdir()
        self.data = folder / "some where" / "data"
        self.path = os.environ["PATH"]
        self.write(self.folder / BACKUP, "restored")

    @staticmethod
    def write(path: Path, text: str) -> None:
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("CREATE TABLE content (text)")
            database.execute("INSERT INTO content VALUES (?)", (text,))

    def fill(self) -> dict[str, bytes]:
        """A database and, as after a kill, the files that belong to it."""
        self.data.mkdir(parents=True)
        self.write(self.data / MAIN, "current")
        (self.data / SHM).write_bytes(b"shm")
        (self.data / WAL).write_bytes(b"wal")
        return self.files()

    def files(self) -> dict[str, bytes]:
        found = (path for path in self.data.rglob("*") if path.is_file() and path.name != LOCK)
        return {path.relative_to(self.data).as_posix(): path.read_bytes() for path in found}

    def restore(self, *change: tuple[str, str]) -> str:
        """Run the block for this system and return what it says."""
        [script] = blocks(LANGUAGE, "bill-collector.lock")
        for old, new in change:
            assert script.count(old) == 1
            script = script.replace(old, new)
        file = self.folder / ("steps.ps1" if WINDOWS else "steps.sh")
        file.write_text(script, "utf-8")
        options = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
        program = shutil.which("powershell" if WINDOWS else "sh")
        assert program is not None
        done = subprocess.run(
            [program, *(options if WINDOWS else []), str(file)],
            cwd=self.folder,
            env={**os.environ, "BILL_COLLECTOR_DATA_DIR": str(self.data), "PATH": self.path},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return done.stdout

    def assert_restored(self) -> None:
        assert (self.data / MAIN).read_bytes() == (self.folder / BACKUP).read_bytes()
        assert not (self.data / SHM).exists() and not (self.data / WAL).exists()
        assert not (self.data / "restore.tmp").exists()


@pytest.fixture
def place(tmp_path: Path) -> Place:
    return Place(tmp_path)


def test_an_existing_installation_is_moved_aside(place: Place) -> None:
    before = place.fill()
    said = place.restore()
    place.assert_restored()
    assert "\nRestored." in said and "NOT" not in said
    [folder] = place.data.glob("before-restore-*")
    assert str(folder) in said
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


@pytest.mark.parametrize("exists", [False, True])
def test_an_empty_installation(place: Place, exists: bool) -> None:
    if exists:
        place.data.mkdir(parents=True)
        # Left by a start that got no further.
        (place.data / LOCK).touch()
    assert place.restore().strip() == "Restored."
    place.assert_restored()
    assert set(place.files()) == {MAIN}
    assert not list(place.data.glob("before-restore-*"))


@pytest.mark.parametrize("backup", ["missing", "empty", "folder"])
def test_without_a_backup_nothing_changes(place: Place, backup: str) -> None:
    before = place.fill()
    (place.folder / BACKUP).unlink()
    if backup == "empty":
        (place.folder / BACKUP).touch()
    elif backup == "folder":
        (place.folder / BACKUP).mkdir()
        (place.folder / BACKUP / "file").touch()
    assert "NOT restored. Your data is as it was." in place.restore()
    assert place.files() == before


def test_a_backup_name_with_spaces(place: Place) -> None:
    place.fill()
    (place.folder / BACKUP).rename(place.folder / "my backup (1).db")
    assert "\nRestored." in place.restore((BACKUP, "my backup (1).db"))
    assert (place.data / MAIN).read_bytes() == (place.folder / "my backup (1).db").read_bytes()


@pytest.fixture
def held(place: Place, request: pytest.FixtureRequest) -> Iterator[Place]:
    """Something keeps one or more of the files from being moved."""
    place.fill()
    if request.param == "running":
        with FileLock(place.data / LOCK):
            yield place
    elif request.param == "database":
        (place.data / SHM).unlink()
        (place.data / WAL).unlink()
        with closing(sqlite3.connect(place.data / MAIN)) as database:
            database.execute("PRAGMA journal_mode=WAL")
            database.execute("INSERT INTO content VALUES ('more')")
            yield place
    elif WINDOWS:
        with (place.data / WAL).open("rb"):
            yield place
    else:
        tools = place.folder / "tools"
        tools.mkdir()
        # Moves the first file and then gives up.
        real = shutil.which("mv")
        first = f'for last; do :; done; {real} "$1" "$last"; exit 1'
        text = f'#!/bin/sh\ncase "$*" in *{WAL}*) {first};; esac\nexec {real} "$@"\n'
        (tools / "mv").write_text(text)
        (tools / "mv").chmod(0o755)
        place.path = f"{tools}{os.pathsep}{place.path}"
        yield place


HELD = [
    "running",
    "one file",
    pytest.param(
        "database", marks=pytest.mark.skipif(not WINDOWS, reason="Linux moves open files")
    ),
]


@pytest.mark.parametrize("held", HELD, indirect=True)
def test_a_file_that_cannot_be_moved_changes_nothing(held: Place) -> None:
    names = {path.name for path in held.data.iterdir()}
    said = held.restore()
    assert "NOT restored. Your data is as it was." in said
    assert "\nRestored." not in f"\n{said}"
    assert {path.name for path in held.data.iterdir()} == names
    with closing(sqlite3.connect(held.data / MAIN)) as database:
        assert database.execute("SELECT text FROM content").fetchone() == ("current",)


@pytest.mark.parametrize("held", ["one file"], indirect=True)
def test_if_the_files_cannot_be_put_back_either(held: Place) -> None:
    """Then the steps say where they are, and nothing takes the place of the database."""
    before = held.files()
    if WINDOWS:
        change = ("Move-Item -LiteralPath $_.FullName $data }", "throw 'refused' }")
    else:
        change = ('mv -n "$old"/* "$data"/ 2>/dev/null', "false")
    said = held.restore(change)
    [folder] = held.data.glob("before-restore-*")
    assert "NOT restored. Do not start the program." in said and str(folder) in said
    assert not (held.data / MAIN).exists()
    assert {Path(name).name: content for name, content in held.files().items()} == before


@pytest.mark.skipif(WINDOWS, reason="permissions of Linux")
def test_a_folder_that_may_not_be_changed(place: Place) -> None:
    before = place.fill()
    place.data.chmod(0o500)
    try:
        assert "NOT restored. Your data is as it was." in place.restore()
        assert place.files() == before
    finally:
        place.data.chmod(0o700)


def test_docker_uses_the_same_command_on_both_systems() -> None:
    """And it survives Windows PowerShell, which drops double quotes inside of arguments."""
    [windows] = blocks("powershell", ":/restore:ro")
    [linux] = blocks("sh", ":/restore:ro")
    bodies = [re.findall(r"-c '([^']*)'", block) for block in (windows, linux)]
    assert bodies[0] == bodies[1] and len(bodies[0]) == 1
    assert '"' not in bodies[0][0]
    # The start depends on the restore.
    assert "if ($LASTEXITCODE -eq 0) { docker compose up -d }" in windows
    assert "&&\ndocker compose up -d" in linux
