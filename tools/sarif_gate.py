"""Fails on high-severity findings of CodeQL, which by itself only uploads them.

Without this a run with findings would be green.
"""

import json
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

# GitHub calls a security severity of 7.0 and more "high".
_HIGH = 7.0


def _rules(run: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tools = [run["tool"]["driver"], *run["tool"].get("extensions", [])]
    return {rule["id"]: rule for tool in tools for rule in tool.get("rules", [])}


def _is_high(result: dict[str, Any], rules: dict[str, dict[str, Any]]) -> bool:
    rule = rules.get(result.get("ruleId", ""))
    if rule is None:
        # Nothing is known about it, so it is not waved through.
        return True
    score = rule.get("properties", {}).get("security-severity")
    if score is not None:
        return float(score) >= _HIGH
    level = result.get("level") or rule.get("defaultConfiguration", {}).get("level")
    return str(level) == "error"


def _findings(files: list[Path]) -> Iterator[str]:
    for file in files:
        runs = json.loads(file.read_text("utf-8"))["runs"]
        if not runs:
            raise ValueError(f"{file.name} holds no analysis")
        for run in runs:
            rules = _rules(run)
            for result in run["results"]:
                if _is_high(result, rules):
                    places = result.get("locations", [{}])
                    place = places[0].get("physicalLocation", {})
                    path = place.get("artifactLocation", {}).get("uri", "?")
                    line = place.get("region", {}).get("startLine", "?")
                    yield f"{result.get('ruleId')}: {path}:{line}"


def main(argv: Sequence[str] | None = None) -> int:
    """Read every SARIF file in the folder that is named."""
    argv = sys.argv[1:] if argv is None else argv
    files = sorted(Path(argv[0]).glob("*.sarif"))
    if not files:
        print("There is no report, so nothing was analysed.")
        return 1
    try:
        found = list(_findings(files))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"The report cannot be read: {error}")
        return 1
    for finding in found:
        print(finding)
    print(f"{len(found)} high-severity findings")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
