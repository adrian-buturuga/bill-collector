"""The one required check of CI: every job succeeded, or was skipped on purpose.

``NEEDS`` is the ``needs`` context of the workflow as JSON, ``EVENT`` the event name and
``PRIVATE`` whether the repository is private. Anything unclear fails.
"""

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path


def _skip_reason(job: str, event: str, private: str) -> str | None:
    """Why this job may be skipped here, if it may."""
    # These two need a public repository or a paid plan.
    if job in ("codeql", "dependency-review") and private == "true":
        return "the repository is private"
    if job == "dependency-review" and event and event != "pull_request":
        return "there is no pull request to compare"
    return None


def _results(text: str) -> dict[str, str]:
    needs = json.loads(text)
    return {job: str(found["result"]) for job, found in needs.items()}


def main(environment: Mapping[str, str] | None = None) -> int:
    """Return 0 only if the run may count as passed."""
    environment = os.environ if environment is None else environment
    try:
        results = _results(environment.get("NEEDS", ""))
    except (ValueError, TypeError, KeyError, AttributeError):
        results = {}
    if not results:
        print("There are no job results to judge.")
        return 1
    lines = ["| job | result | why it may be skipped |", "| --- | --- | --- |"]
    failed = []
    for job, result in sorted(results.items()):
        reason = None
        if result == "skipped":
            reason = _skip_reason(job, environment.get("EVENT", ""), environment.get("PRIVATE", ""))
        lines.append(f"| {job} | {result} | {reason or ''} |")
        if result != "success" and reason is None:
            failed.append(job)
    lines += ["", f"Failed: {', '.join(failed)}" if failed else "All required checks passed."]
    text = "\n".join(lines) + "\n"
    print(text)
    if summary := environment.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as file:
            file.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
