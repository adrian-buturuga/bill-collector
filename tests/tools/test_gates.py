"""The scripts that decide whether a workflow passes. Each must fail when in doubt."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import audit
import ci_gate
import release_check
import sarif_gate
import scan

ALL_GOOD = {name: {"result": "success"} for name in ("checks", "codeql", "dependency-review")}


def gate(results: dict[str, str], *, event: str = "pull_request", private: str = "false") -> int:
    needs = {**ALL_GOOD, **{name: {"result": result} for name, result in results.items()}}
    environment = {"NEEDS": json.dumps(needs), "EVENT": event, "PRIVATE": private}
    return ci_gate.main(environment)


def test_the_gate_passes_when_everything_succeeded() -> None:
    assert gate({}) == 0


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", "", "neutral"])
def test_the_gate_needs_success(result: str) -> None:
    assert gate({"checks": result}) == 1


def test_only_deliberate_skips_pass(capsys: pytest.CaptureFixture[str]) -> None:
    skipped = {"codeql": "skipped", "dependency-review": "skipped"}
    assert gate(skipped, private="true") == 0
    assert "private" in capsys.readouterr().out
    assert gate(skipped) == 1
    assert gate({"codeql": "skipped"}, event="push") == 1
    assert gate({"dependency-review": "skipped"}, event="push") == 0
    assert gate(skipped, private="") == 1
    assert gate({"codeql": "failure"}, private="true") == 1


@pytest.mark.parametrize("needs", ["", "{}", "[]", "nonsense", '{"checks": {}}'])
def test_the_gate_fails_without_results(needs: str) -> None:
    assert ci_gate.main({"NEEDS": needs, "EVENT": "push", "PRIVATE": "false"}) == 1


def test_the_gate_writes_a_summary(tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    environment = {
        "NEEDS": json.dumps(ALL_GOOD | {"codeql": {"result": "skipped"}}),
        "EVENT": "push",
        "PRIVATE": "true",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    assert ci_gate.main(environment) == 0
    assert "| codeql | skipped | the repository is private |" in summary.read_text("utf-8")


def sarif(folder: Path, *results: dict[str, Any], score: str | None = "8.8") -> Path:
    properties = {} if score is None else {"security-severity": score}
    rules = [{"id": "py/injection", "properties": properties}]
    run: dict[str, Any] = {"tool": {"driver": {"name": "CodeQL"}, "extensions": [{"rules": rules}]}}
    run["results"] = list(results)
    (folder / "python.sarif").write_text(json.dumps({"runs": [run]}))
    return folder


FOUND = {"ruleId": "py/injection", "level": "warning", "message": {"text": "x"}}


@pytest.mark.parametrize(("score", "code"), [("7.0", 1), ("9.8", 1), ("6.9", 0)])
def test_a_high_severity_finding_fails(tmp_path: Path, score: str, code: int) -> None:
    assert sarif_gate.main([str(sarif(tmp_path, FOUND, score=score))]) == code


def test_an_error_without_a_score_and_an_unknown_rule_fail(tmp_path: Path) -> None:
    assert sarif_gate.main([str(sarif(tmp_path, {**FOUND, "level": "error"}, score=None))]) == 1
    assert sarif_gate.main([str(sarif(tmp_path, FOUND, score=None))]) == 0
    assert sarif_gate.main([str(sarif(tmp_path, {**FOUND, "ruleId": "py/other"}))]) == 1


def test_no_findings_pass_but_no_report_fails(tmp_path: Path) -> None:
    assert sarif_gate.main([str(tmp_path)]) == 1
    assert sarif_gate.main([str(sarif(tmp_path))]) == 0
    (tmp_path / "python.sarif").write_text('{"runs": []}')
    assert sarif_gate.main([str(tmp_path)]) == 1


def release(
    *,
    tag: str = "v0.1.0",
    ref: str = "refs/tags/v0.1.0",
    private: str = "false",
    on_main: int = 0,
    answer: int = 0,
    issues: str = "[]",
    label: int = 0,
) -> int:
    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[0] == "git":
            return subprocess.CompletedProcess(command, on_main, "", "")
        if command[-1] == "repos/someone/bill-collector/labels/release-blocker":
            return subprocess.CompletedProcess(command, label, "{}", "")
        assert "labels=release-blocker" in command[-1] and "state=open" in command[-1]
        return subprocess.CompletedProcess(command, answer, issues, "")

    environment = {
        "GITHUB_REF": ref,
        "GITHUB_REF_NAME": tag,
        "GITHUB_SHA": "0" * 40,
        "GITHUB_REPOSITORY": "someone/bill-collector",
        "PRIVATE": private,
    }
    return release_check.main(environment, run, version="0.1.0")


def test_a_good_tag_without_blockers_is_released() -> None:
    assert release() == 0


@pytest.mark.parametrize(
    "wrong",
    [
        {"tag": "v0.2.0", "ref": "refs/tags/v0.2.0"},
        {"tag": "0.1.0", "ref": "refs/tags/0.1.0"},
        {"ref": "refs/heads/v0.1.0"},
        {"on_main": 1},
        {"on_main": 128},
        {"private": "true"},
        {"private": ""},
        {"issues": '[{"number": 3}]'},
        {"answer": 1},
        {"answer": 1, "issues": "[]"},
        {"issues": ""},
        {"issues": '{"message": "Not Found"}'},
        # Without the label no issue can carry it, and the search finds none.
        {"label": 1},
    ],
    ids=str,
)
def test_anything_else_stops_the_release(wrong: dict[str, Any]) -> None:
    assert release(**wrong) == 1


@pytest.mark.parametrize(
    ("output", "good"),
    [
        ("INF 42 commits scanned.\nINF no leaks found", True),
        ("INF 43 commits scanned.", True),
        ("INF 41 commits scanned.", False),
        ("INF 0 commits scanned.\nINF no leaks found", False),
        ("ERR fatal: detected dubious ownership\nINF no leaks found", False),
        ("", False),
    ],
)
def test_a_secret_scan_that_saw_too_little_fails(output: str, good: bool) -> None:
    assert (scan.history_problem(output, expected=42) is None) is good


def test_only_the_configuration_can_excuse_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither a comment beside the secret nor a second list."""
    commands: list[tuple[str, ...]] = []

    def container(tool: str, *command: str, **_: Any) -> tuple[int, str]:
        commands.append(command)
        return 0, "1 commits scanned."

    monkeypatch.setattr(scan, "_container", container)
    monkeypatch.setattr(scan, "_git", lambda *args: "false" if args[0] == "rev-parse" else "a")
    scan.secrets_in_history()
    assert "--ignore-gitleaks-allow" in commands[0]


def test_a_second_list_of_excused_secrets_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".gitleaksignore").touch()
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    with pytest.raises(scan.Failed, match="gitleaksignore"):
        scan.secrets_in_history()


def grype(**changes: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "matches": [],
        "distro": {"name": "debian", "version": "13.8"},
        "descriptor": {"db": {"status": {"valid": True, "built": "2026-12-23T06:20:21Z"}}},
    }
    return report | changes


def test_a_scan_of_a_known_system_with_a_database_counts() -> None:
    assert scan.grype_problem(grype()) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"distro": {}},
        {"distro": {"name": "", "version": ""}},
        {"distro": None},
        {"descriptor": {}},
        {"descriptor": {"db": {"status": {}}}},
        {"descriptor": {"db": {"status": {"valid": False, "built": "2026-12-23T06:20:21Z"}}}},
        {"descriptor": {"db": {"status": {"valid": True}}}},
        {"matches": None},
    ],
    ids=str,
)
def test_a_scan_that_may_have_seen_nothing_fails(changes: dict[str, Any]) -> None:
    assert scan.grype_problem(grype(**changes)) is not None


def test_an_exception_for_the_image_ends_when_there_is_a_fix() -> None:
    rules = scan.ignore_rules(["CVE-2026-0001"])
    assert {rule["vulnerability"] for rule in rules} == {"CVE-2026-0001"}
    # Every state that Grype knows, except "fixed".
    assert {rule["fix-state"] for rule in rules} == {"not-fixed", "wont-fix", "unknown"}
    assert scan.ignore_rules([]) == []


def dependency(name: str, **fields: Any) -> dict[str, Any]:
    return {"name": name, **({"version": "1", "vulns": []} | fields)}


SELF = {"name": "bill-collector", "skip_reason": "distribution marked as editable"}


def test_a_clean_audit_passes() -> None:
    assert audit.problems({"dependencies": [dependency("httpx"), SELF]}) == []


@pytest.mark.parametrize(
    ("report", "word"),
    [
        ({"dependencies": [SELF]}, "nothing"),
        ({"dependencies": []}, "nothing"),
        ({}, "nothing"),
        (
            {"dependencies": [dependency("httpx"), {"name": "h11", "skip_reason": "not found"}]},
            "h11",
        ),
        (
            {"dependencies": [dependency("h11", vulns=[{"id": "GHSA-1", "fix_versions": ["2"]}])]},
            "GHSA-1",
        ),
    ],
)
def test_an_audit_that_skipped_or_found_something_fails(report: dict[str, Any], word: str) -> None:
    [problem] = audit.problems(report)
    assert word in problem


def finding(severity: str, state: str) -> dict[str, Any]:
    vulnerability = {"id": "CVE-2026-0001", "severity": severity, "fix": {"state": state}}
    return {"vulnerability": vulnerability, "artifact": {"name": "lib", "version": "1"}}


@pytest.mark.parametrize(
    ("severity", "state", "blocked"),
    [
        ("Critical", "fixed", 1),
        ("High", "fixed", 1),
        ("Medium", "fixed", 0),
        ("High", "not-fixed", 0),
        ("Critical", "unknown", 0),
    ],
)
def test_only_serious_findings_with_a_fix_block(severity: str, state: str, blocked: int) -> None:
    report = {"matches": [finding(severity, state)]}
    assert len(scan.blocking(report)) == blocked


def test_serious_findings_without_a_fix_are_listed() -> None:
    def match(found: str, name: str, severity: str, state: str) -> dict[str, Any]:
        result = finding(severity, state)
        result["vulnerability"]["id"] = found
        result["artifact"]["name"] = name
        return result

    report = {
        "matches": [
            match("CVE-2026-0002", "libpam0g", "High", "wont-fix"),
            match("CVE-2026-0002", "libpam-modules", "High", "wont-fix"),
            match("CVE-2026-0002", "libpam0g", "High", "wont-fix"),
            match("CVE-2026-0003", "perl", "Critical", "not-fixed"),
            match("CVE-2026-0004", "zlib", "Medium", "not-fixed"),
            match("CVE-2026-0005", "curl", "High", "fixed"),
        ]
    }
    assert scan.unfixed(report) == [
        "CVE-2026-0003 (Critical, not-fixed): perl 1",
        "CVE-2026-0002 (High, wont-fix): libpam-modules 1, libpam0g 1",
    ]


@pytest.mark.parametrize(
    ("severity", "state", "nightly", "word"),
    [
        ("High", "fixed", False, "can be fixed"),
        ("High", "fixed", True, "can be fixed"),
        ("High", "not-fixed", False, None),
        ("High", "not-fixed", True, "written exception"),
        ("Critical", "wont-fix", True, "written exception"),
        ("Medium", "not-fixed", True, None),
    ],
)
def test_only_the_nightly_scan_fails_without_a_written_exception(
    severity: str, state: str, nightly: bool, word: str | None
) -> None:
    report = {"matches": [finding(severity, state)]}
    problem = scan.image_problem(report, needs_exceptions=nightly)
    assert (problem is None) if word is None else (word in str(problem))


def test_the_option_of_the_nightly_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(scan, "image", lambda platform, **options: seen.append(options))
    assert scan.main(["image"]) == scan.main(["image", "--needs-exceptions"]) == 0
    assert seen == [{"needs_exceptions": False}, {"needs_exceptions": True}]


@pytest.mark.parametrize(
    ("severity", "blocked"),
    [
        ("ERROR", 1),
        ("HIGH", 1),
        ("CRITICAL", 1),
        ("?", 1),
        ("WARNING", 0),
        ("MEDIUM", 0),
        ("LOW", 0),
        ("INFO", 0),
    ],
)
def test_only_high_severity_findings_of_semgrep_block(severity: str, blocked: int) -> None:
    result = {
        "check_id": "a.rule",
        "path": "src/x.py",
        "start": {"line": 3},
        "extra": {"severity": severity},
    }
    high, other = scan.semgrep_findings({"results": [result]})
    assert (len(high), len(other)) == (blocked, 1 - blocked)
