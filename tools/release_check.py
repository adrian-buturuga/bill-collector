"""Everything that must be true before a release is built. When in doubt, no release.

Reads ``GITHUB_REF``, ``GITHUB_REF_NAME``, ``GITHUB_SHA``, ``GITHUB_REPOSITORY`` and
``PRIVATE``, and needs ``git`` with the main branch fetched and ``gh`` with a token.
"""

import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

Run = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

_LABEL = "release-blocker"
_TAG = re.compile(r"v\d+\.\d+\.\d+")


def _run(command: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)


def _project_version() -> str:
    with (Path(__file__).parents[1] / "pyproject.toml").open("rb") as file:
        return str(tomllib.load(file)["project"]["version"])


def _blocker_problem(repository: str, run: Run) -> str | None:
    if run(["gh", "api", f"repos/{repository}/labels/{_LABEL}"]).returncode != 0:
        # The search below then finds nothing, whatever is wrong.
        return f"there is no label {_LABEL}, or it could not be read"
    query = f"repos/{repository}/issues?labels={_LABEL}&state=open&per_page=1"
    done = run(["gh", "api", query])
    try:
        issues = json.loads(done.stdout) if done.returncode == 0 else None
    except ValueError:
        issues = None
    if not isinstance(issues, list):
        return "the open release-blocker issues could not be read"
    return "an issue labelled release-blocker is open" if issues else None


def _problems(environment: Mapping[str, str], run: Run, version: str) -> Iterator[str]:
    tag = environment.get("GITHUB_REF_NAME", "")
    if not _TAG.fullmatch(tag) or environment.get("GITHUB_REF") != f"refs/tags/{tag}":
        yield "this is not a version tag such as v1.2.3"
    elif tag != f"v{version}":
        yield f"the tag does not match the version {version} in pyproject.toml"
    commit = environment.get("GITHUB_SHA", "")
    on_main = ["git", "merge-base", "--is-ancestor", commit, "refs/remotes/origin/main"]
    if not commit or run(on_main).returncode != 0:
        yield "the tagged commit is not on the main branch"
    # Keyless signing records the repository in a public log.
    if environment.get("PRIVATE") != "false":
        yield "the repository is not public"
    if problem := _blocker_problem(environment.get("GITHUB_REPOSITORY", ""), run):
        yield problem


def main(
    environment: Mapping[str, str] | None = None, run: Run = _run, version: str | None = None
) -> int:
    """Return 0 only if the release may go on."""
    environment = os.environ if environment is None else environment
    problems = list(_problems(environment, run, version or _project_version()))
    for problem in problems:
        print(f"No release: {problem}.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
