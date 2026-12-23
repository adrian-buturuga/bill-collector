import sys
from pathlib import Path

import pytest

from bill_collector import files

TABLE = """\
22 1 0:20 / / rw,relatime shared:1 - overlay overlay rw,lowerdir=/a
23 22 0:21 / /memory rw,nosuid - tmpfs tmpfs rw,size=65536k
24 22 8:1 /k /keys rw,relatime master:3 - ext4 /dev/sda1 rw
25 22 8:1 /n /my\\040keys rw - ext4 /dev/sda1 rw
26 22 8:1 /s /run/secrets/key ro - ext4 /dev/sda1 rw
27 22 0:30 / /run/secrets/swarm ro - tmpfs tmpfs ro
28 22 8:1 /h /home rw - ext4 /dev/sda1 rw
29 28 0:31 / /home rw - tmpfs tmpfs rw
"""


@pytest.mark.skipif(sys.platform == "win32", reason="mount points of Linux")
@pytest.mark.parametrize(
    ("path", "outside", "inside"),
    [
        ("/memory/new.key", True, True),
        ("/memoryfiles/new.key", False, True),
        ("/keys/new.key", False, False),
        ("/keys/../memory/new.key", True, True),
        ("/my keys/new.key", False, False),
        ("/new.key", False, True),
        ("/run/secrets/key", False, False),
        ("/run/secrets/swarm", False, False),
        ("/run/secrets/made-here", False, True),
        ("/home/new.key", True, True),
    ],
)
def test_short_lived_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, outside: bool, inside: bool
) -> None:
    table = tmp_path / "mountinfo"
    table.write_text(TABLE)
    monkeypatch.setattr(files, "_MOUNTS", table)
    assert files.is_short_lived(Path(path), in_container=False) is outside
    assert files.is_short_lived(Path(path), in_container=True) is inside


def test_a_system_without_a_mount_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "_MOUNTS", tmp_path / "missing")
    assert not files.is_short_lived(tmp_path / "key", in_container=True)
