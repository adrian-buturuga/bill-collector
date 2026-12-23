"""Runs pip-audit on this environment and fails if it left anything out.

By itself pip-audit only mentions a dependency that it could not look up, and passes.
"""

import json
import subprocess
import sys
from typing import Any

import check_exceptions

# Installed in editable mode, and not on PyPI.
_OURSELVES = "bill-collector"


def problems(report: dict[str, Any]) -> list[str]:
    """Every known vulnerability, and every dependency that was not looked up."""
    dependencies = report.get("dependencies", [])
    skipped = [item for item in dependencies if "skip_reason" in item]
    checked = [item for item in dependencies if "skip_reason" not in item]
    found = [
        f"{item['name']} was not checked: {item['skip_reason']}"
        for item in skipped
        if item["name"] != _OURSELVES
    ]
    if not checked:
        found.append("nothing was checked")
    for item in checked:
        for vulnerability in item["vulns"]:
            names = " ".join([vulnerability["id"], *vulnerability.get("aliases", [])])
            fixes = ", ".join(vulnerability.get("fix_versions", [])) or "no version"
            found.append(f"{item['name']} {item['version']}: {names}, fixed in {fixes}")
    return found


def main() -> int:
    """Return 0 only if everything was checked and nothing was found."""
    ids = check_exceptions.ids_for("pip-audit")
    if ids is None:
        return 1
    command = [sys.executable, "-m", "pip_audit", "--skip-editable", "--format=json"]
    done = subprocess.run(
        [*command, "--progress-spinner=off", *(f"--ignore-vuln={found}" for found in ids)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )
    try:
        report = json.loads(done.stdout)
    except ValueError:
        print(done.stderr, "pip-audit gave no result", sep="\n", file=sys.stderr)
        return 1
    found = problems(report)
    print(*found, sep="\n", end="\n" if found else "")
    print(f"pip-audit: {len(report.get('dependencies', []))} packages, {len(found)} problems")
    return 1 if found or done.returncode != 0 else 0


if __name__ == "__main__":
    sys.exit(main())
