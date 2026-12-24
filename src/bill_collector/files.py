"""Putting new files in place, and telling where they would not last."""

import os
import re
import sys
from pathlib import Path, PurePath

_MOUNTS = Path("/proc/self/mountinfo")
_MEMORY = frozenset({"tmpfs", "ramfs"})
_SECRET_MOUNT = Path("/run/secrets")


def give_name(temporary: Path, target: Path) -> bool:
    """Move a finished file to its final name in the same folder, never replacing anything.

    Raises :class:`FileExistsError` if the name is taken. ``False``, with nothing done, if the
    file system has no safe way to do this.
    """
    if sys.platform != "win32":
        # Renaming would replace a file there; a second name for the same file never does.
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise
        except OSError:
            return False
        temporary.unlink()
        return True
    # Windows never replaces a file here.
    temporary.rename(target)
    return True


def _mount_of(path: PurePath, table: str) -> tuple[PurePath, str]:
    """The mount point a path belongs to and its kind of file system."""
    found, kind = PurePath("/"), ""
    for line in table.splitlines():
        mounted, _, source = line.partition(" - ")
        # Spaces and the like are written as octal numbers.
        name = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), mounted.split()[4])
        point = PurePath(name)
        # Of two mounts at one place, the later one hides the other.
        if path.is_relative_to(point) and point.is_relative_to(found):
            found, kind = point, source.split()[0]
    return found, kind


def is_short_lived(path: Path, *, in_container: bool) -> bool:
    """Whether a file there would be gone after a restart, or along with its container.

    Only Linux tells. Whatever is not mounted into a container is part of it.
    """
    try:
        table = _MOUNTS.read_text("utf-8", errors="replace")
    except OSError:
        return False
    path = path.resolve()
    point, kind = _mount_of(path, table)
    if in_container and point == PurePath("/"):
        return True
    # Container systems may hand over secrets in memory; the original is kept elsewhere.
    return kind in _MEMORY and not path.is_relative_to(_SECRET_MOUNT)
