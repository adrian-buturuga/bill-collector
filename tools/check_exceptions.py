"""Checks ``security-exceptions.yml`` and prints the ignore list of a scanner.

A known vulnerability may only be ignored with a written reason, an owner and a date. Nothing
is printed unless the whole file is sound, so a broken file never ignores anything.
"""

import argparse
import re
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

_FIELDS = ("id", "scanner", "reason", "owner", "expires")
_SCANNERS = ("pip-audit", "grype", "zap")
_LONGEST = timedelta(days=180)
# Nothing else gets onto a command line or into a scanner's configuration.
_ID = re.compile(r"CVE-\d{4}-\d{4,}|GHSA(-[0-9a-z]{4}){3}|PYSEC-\d{4}-\d+")
# The number of a rule of ZAP, for a finding of medium risk.
_ZAP_ID = re.compile(r"ZAP-\d+")


class _Loader(yaml.SafeLoader):
    """Refuses a name that is given twice, of which YAML would silently keep the second."""


def _mapping(loader: _Loader, node: yaml.MappingNode) -> dict[Any, Any]:
    names = [loader.construct_object(key) for key, _ in node.value]
    if len(names) != len(set(map(str, names))):
        raise yaml.constructor.ConstructorError(problem="a name is given twice")
    return loader.construct_mapping(node)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _load(path: Path) -> list[Any]:
    # A SafeLoader of our own, which builds plain values only.
    loader = _Loader(path.read_text("utf-8"))
    try:
        data = loader.get_single_data()
    finally:
        loader.dispose()
    if not isinstance(data, dict) or list(data) != ["exceptions"]:
        raise ValueError('the file must hold "exceptions:" and nothing else')
    if not isinstance(data["exceptions"], list):
        raise ValueError('"exceptions" must be a list; write [] for none')
    return data["exceptions"]


def _expiry(value: object, today: date) -> str | None:
    """What is wrong with the date, if anything."""
    # A datetime is a date too, but a time of day has no meaning here.
    if type(value) is not date:
        return "expires must be a date such as 2027-01-31"
    if value < today:
        return f"expired on {value}; fix the problem or decide again"
    if value > today + _LONGEST:
        return f"expires more than {_LONGEST.days} days ahead"
    return None


def _problems(entry: object, today: date) -> list[str]:
    if not isinstance(entry, dict):
        return ["is not a set of fields"]
    found = [f"{name} is missing" for name in _FIELDS if name not in entry]
    found += [f"{name} is not a known field" for name in entry if name not in _FIELDS]
    if found:
        return found
    texts = ("id", "reason", "owner")
    found = [f"{name} must be a text" for name in texts if not _is_text(entry[name])]
    if entry["scanner"] not in _SCANNERS:
        found.append(f"scanner must be one of {', '.join(_SCANNERS)}")
    pattern = _ZAP_ID if entry["scanner"] == "zap" else _ID
    if _is_text(entry["id"]) and not pattern.fullmatch(entry["id"]):
        found.append("id must be a CVE, GHSA or PYSEC number, or for zap one such as ZAP-10038")
    if problem := _expiry(entry["expires"], today):
        found.append(problem)
    return found


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check(entries: list[Any], today: date) -> list[str]:
    found: list[str] = []
    seen: set[tuple[str, str]] = set()
    for number, entry in enumerate(entries, 1):
        problems = _problems(entry, today)
        if not problems:
            key = (entry["scanner"], entry["id"])
            problems = ["is there twice"] if key in seen else []
            seen.add(key)
        found += [f"exception {number}: {problem}" for problem in problems]
    return found


def _sound_entries(file: Path, today: date | None) -> list[dict[str, Any]] | None:
    """The entries, or ``None`` after saying what is wrong with the file."""
    try:
        entries = _load(file)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"{file}: {error}", file=sys.stderr)
        return None
    problems = _check(entries, today or datetime.now(UTC).date())
    if problems:
        print(*(f"{file}: {problem}" for problem in problems), sep="\n", file=sys.stderr)
        return None
    return entries


def ids_for(scanner: str) -> list[str] | None:
    """The IDs this scanner ignores, or ``None`` if the delivered file is not sound."""
    entries = _sound_entries(Path(__file__).parents[1] / "security-exceptions.yml", None)
    if entries is None:
        return None
    return [entry["id"] for entry in entries if entry["scanner"] == scanner]


def main(argv: Sequence[str] | None = None, *, today: date | None = None) -> int:
    """Check the file, and print the IDs for one scanner if asked for."""
    parser = argparse.ArgumentParser(description="Check the security exceptions.")
    parser.add_argument("file", type=Path, nargs="?", default=Path("security-exceptions.yml"))
    parser.add_argument("--list", choices=_SCANNERS, help="print the IDs this scanner ignores")
    args = parser.parse_args(argv)
    entries = _sound_entries(args.file, today)
    if entries is None:
        return 1
    if args.list:
        for entry in entries:
            if entry["scanner"] == args.list:
                print(entry["id"])
    else:
        print(f"{args.file}: {len(entries)} exceptions, all valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
