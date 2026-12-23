"""The steps that compose.yaml tells the owner to follow, as far as they can be tried out."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).parents[1] / "compose.yaml"


def comments() -> list[str]:
    lines = COMPOSE.read_text("utf-8").splitlines()
    return [line.removeprefix("#").strip() for line in lines if line.startswith("#")]


def section(heading: str) -> str:
    """The comment lines from a heading to the next empty one before unindented text."""
    lines = comments()
    start = next(number for number, line in enumerate(lines) if line.startswith(heading))
    ends = (n for n in range(start + 1, len(lines)) if lines[n].startswith("Only "))
    return "\n".join(lines[start : next(ends)])


def copy_commands() -> list[str]:
    return [line for line in comments() if line.startswith("cp ")]


def test_lost_key_looks_for_the_copy_before_making_a_new_key() -> None:
    steps = section("Lost key")
    assert "copy" in steps and "reset-credentials" in steps
    assert steps.index("bill_collector.key.copy") < steps.index("reset-credentials")
    assert steps.index("bill_collector.key.copy") < steps.index("step 2")


@pytest.mark.skipif(sys.platform == "win32", reason="the commands for macOS and Linux")
def test_the_copy_commands_never_replace_a_copy(tmp_path: Path) -> None:
    commands = copy_commands()
    assert commands
    shell = shutil.which("sh")
    assert shell is not None
    for number, command in enumerate(commands):
        home = tmp_path / str(number)
        (home / "secrets").mkdir(parents=True)
        source, target = command.split()[-2:]
        source_path = home / source.removeprefix("~/")
        target_path = home / target.removeprefix("~/")
        source_path.write_text("new")
        target_path.write_text("the last good key")
        subprocess.run([shell, "-c", command], cwd=home, env={"HOME": str(home)}, check=False)
        assert target_path.read_text() == "the last good key", command


def test_neither_the_log_nor_the_memory_can_grow_without_end() -> None:
    service = yaml.safe_load(COMPOSE.read_text("utf-8"))["services"]["bill-collector"]
    assert service["logging"] == {
        "driver": "json-file",
        "options": {"max-size": "10m", "max-file": "3"},
    }
    assert service["mem_limit"] == "512m"
