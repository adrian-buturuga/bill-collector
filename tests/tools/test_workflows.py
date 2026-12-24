"""Rules for the workflows that nothing else would notice being broken."""

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
PINNED = re.compile(r"uses: [\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")


def load(path: Path) -> dict[Any, Any]:
    found: dict[Any, Any] = yaml.safe_load(path.read_text("utf-8"))
    return found


def jobs(path: Path) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = load(path)["jobs"]
    return found


def steps() -> Iterator[tuple[str, dict[str, Any]]]:
    for path in WORKFLOWS:
        for name, job in jobs(path).items():
            for step in job.get("steps", []):
                yield f"{path.name}: {name}", step


def test_there_are_the_three_workflows() -> None:
    assert [path.name for path in WORKFLOWS] == ["ci.yml", "nightly.yml", "release.yml"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_action_is_pinned_to_a_commit(path: Path) -> None:
    used = [line.strip(" -") for line in path.read_text("utf-8").splitlines() if "uses:" in line]
    others = [line for line in used if not line.startswith("uses: ./")]
    assert others and all(PINNED.match(line) for line in others), others


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_image_is_pinned_by_digest(path: Path) -> None:
    inputs = r"(?m)^ +(?:image: |driver-opts: image=)(\S+)$"
    images = re.findall(inputs, path.read_text("utf-8"))
    assert all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in images), images


def test_every_scanner_image_is_pinned_by_digest() -> None:
    lines = (ROOT / "tools" / "scanners" / "Dockerfile").read_text("utf-8").splitlines()
    images = [line for line in lines if line.startswith("FROM ")]
    assert len(images) == 8
    assert all(re.search(r"@sha256:[0-9a-f]{64} AS \w+$", image) for image in images)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_nothing_runs_with_more_than_it_needs(path: Path) -> None:
    workflow = load(path)
    # YAML reads the key "on" as true.
    triggers = workflow[True]
    assert not {"pull_request_target", "workflow_run", "issue_comment"} & set(triggers)
    assert workflow["permissions"] == {"contents": "read"}
    writers = {
        (name, scope)
        for name, job in workflow["jobs"].items()
        for scope, level in job.get("permissions", {}).items()
        if level != "read"
    }
    allowed = {
        "ci.yml": {("codeql", "security-events")},
        "nightly.yml": set(),
        "release.yml": {
            ("checks", "security-events"),
            ("publish", "contents"),
            ("publish", "packages"),
            ("publish", "id-token"),
        },
    }
    assert writers == allowed[path.name]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_job_has_a_time_limit(path: Path) -> None:
    # A job that calls another workflow cannot have one; the jobs there do.
    unlimited = [
        name
        for name, job in jobs(path).items()
        if "uses" not in job and "timeout-minutes" not in job
    ]
    assert unlimited == []


def test_no_checkout_keeps_the_token() -> None:
    checkouts = [step for _, step in steps() if "actions/checkout@" in step.get("uses", "")]
    assert checkouts
    assert all(step["with"]["persist-credentials"] is False for step in checkouts)


def test_scripts_take_no_text_from_the_event() -> None:
    """Titles and branch names would become commands; values go through the environment."""
    assert [where for where, step in steps() if "${{" in step.get("run", "")] == []


def test_all_scans_but_those_of_a_pull_request_need_an_exception_for_every_finding() -> None:
    scans = [
        (where, step["run"]) for where, step in steps() if "nox -s scan" in step.get("run", "")
    ]
    strict = [where for where, command in scans if "--needs-exceptions" in command]
    lenient = [where for where, command in scans if "--needs-exceptions" not in command]
    assert strict == ["nightly.yml: image", "release.yml: build", "release.yml: build"]
    assert lenient and all(where.startswith("ci.yml: ") for where in lenient)


def test_the_one_required_check_waits_for_every_job() -> None:
    found = jobs(ROOT / ".github" / "workflows" / "ci.yml")
    assert sorted(found["gate"]["needs"]) == sorted(set(found) - {"gate"})
    assert found["gate"]["if"] == "${{ always() }}"


def test_a_release_is_only_started_by_a_version_tag() -> None:
    path = ROOT / ".github" / "workflows" / "release.yml"
    assert load(path)[True] == {"push": {"tags": ["v[0-9]+.[0-9]+.[0-9]+"]}}
    found = jobs(path)
    assert found["checks"]["needs"] == "allowed"
    assert found["build"]["needs"] == "checks"
    assert found["publish"]["needs"] == "build"


def publish_script(name: str) -> str:
    found = jobs(ROOT / ".github" / "workflows" / "release.yml")["publish"]["steps"]
    [script] = [step["run"] for step in found if step.get("name") == name]
    return str(script)


def test_blockers_are_looked_for_again_right_before_publishing() -> None:
    """A release can wait for days for its approval."""
    publish = jobs(ROOT / ".github" / "workflows" / "release.yml")["publish"]
    assert publish["permissions"]["issues"] == "read"
    names = [step.get("name") for step in publish["steps"]]
    assert names.index("Look for blockers again") + 1 == names.index("Push and sign the image")


@pytest.mark.skipif(sys.platform == "win32", reason="the job runs on Linux")
@pytest.mark.parametrize(
    ("label", "issues", "code"),
    [
        ("exit 0", "echo 0", 0),
        ("exit 0", "echo 1", 1),
        ("exit 1", "echo 0", 1),
        ("exit 0", "exit 1", 1),
    ],
)
def test_a_blocker_stops_the_publishing(tmp_path: Path, label: str, issues: str, code: int) -> None:
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/sh\ncase "$*" in *labels/release-blocker*) {label};; esac\n{issues}\n')
    gh.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    done = subprocess.run(
        [bash, "-e", "-c", publish_script("Look for blockers again")],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "GITHUB_REPOSITORY": "a/b"},
        check=False,
    )
    assert done.returncode == code


def test_the_publishing_job_runs_nothing_from_the_repository() -> None:
    publish = jobs(ROOT / ".github" / "workflows" / "release.yml")["publish"]
    text = yaml.safe_dump(publish)
    for word in ("actions/checkout", "uv ", "nox", "buildx", "tools/", "docker build"):
        assert word not in text


@pytest.mark.parametrize("name", ["README.md", "CONTRIBUTING.md", "SECURITY.md"])
def test_links_to_files_lead_somewhere(name: str) -> None:
    """MkDocs checks the links under docs; these files are outside it."""
    text = (ROOT / name).read_text("utf-8")
    links = re.findall(r"\]\((?!https?:)([^)#]+)", text)
    assert [link for link in links if not (ROOT / link).exists()] == []
