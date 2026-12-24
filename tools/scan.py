"""The checks that run in containers, the same on the owner's machine and in CI.

``python tools/scan.py secrets|semgrep|hadolint|actionlint`` checks the sources.
``python tools/scan.py image --platform linux/amd64`` builds the image, writes its list of
packages (SBOM), scans it and starts it. Everything needs Docker. The tool images, pinned by
digest, are named in ``tools/scanners/Dockerfile``.

A scanner that looked at nothing reports nothing, so each result is also checked for that.
"""

import argparse
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import check_exceptions

ROOT = Path(__file__).parents[1]
OUT = ROOT / "build" / "scan"
_BLOCKING = ("high", "critical")


class Failed(Exception):
    """A check did not pass; the text says why."""


def tool_image(name: str) -> str:
    """The image of a tool, with its digest."""
    text = (ROOT / "tools" / "scanners" / "Dockerfile").read_text("utf-8")
    found = re.search(rf"^FROM (\S+@sha256:[0-9a-f]{{64}}) AS {name}$", text, re.MULTILINE)
    if found is None:
        raise Failed(f"tools/scanners/Dockerfile pins no image for {name}")
    return found[1]


def _docker(*args: str, check: bool = True, capture: bool = False) -> str:
    done = subprocess.run(
        [shutil.which("docker") or "docker", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    output = done.stdout or ""
    if check and done.returncode != 0:
        print(output)
        raise Failed(f"docker {args[0]} ended with exit code {done.returncode}")
    return output


def _container(
    tool: str,
    *command: str,
    mounts: Sequence[str] = (),
    env: Sequence[str] = (),
    network: bool = False,
    capture: bool = False,
) -> tuple[int, str]:
    """Run a tool; it sees only what is mounted, and the network only if it needs rules."""
    name = f"bc-scan-{tool}-{secrets.token_hex(4)}"
    # Some of the images have no /tmp that a user other than root may write to.
    args = ["run", "--rm", "--name", name, "--workdir", "/src", "--tmpfs=/tmp:mode=1777"]
    if not network:
        args += ["--network", "none"]
    if sys.platform != "win32":
        # So that what a tool writes belongs to whoever started it.
        args += ["--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"]
    for mount in mounts:
        args += ["--volume", mount]
    for variable in env:
        args += ["--env", variable]
    done = subprocess.run(
        [shutil.which("docker") or "docker", *args, tool_image(tool), *command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    return done.returncode, done.stdout or ""


def _sources() -> str:
    return f"{ROOT}:/src:ro"


def _git(*args: str) -> str:
    done = subprocess.run(
        [shutil.which("git") or "git", "-C", str(ROOT), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


# Secrets


def history_problem(output: str, *, expected: int) -> str | None:
    """Why the output of the secret scan does not show that the whole history was read."""
    if re.search(r"\bERR\b|\bFTL\b|fatal:", output):
        return "the scan reported an error"
    found = re.search(r"(\d+) commits scanned", output)
    if found is None:
        return "the scan did not say how many commits it read"
    if int(found[1]) < expected:
        return f"the scan read {found[1]} commits, but the history has {expected} to read"
    return None


def secrets_in_history() -> None:
    """Gitleaks over every commit of every branch."""
    if (ROOT / ".gitleaksignore").exists():
        # Gitleaks reads it by itself, and it cannot be told not to.
        raise Failed("exceptions belong into .gitleaks.toml, not into .gitleaksignore")
    if _git("rev-parse", "--is-shallow-repository") != "false":
        raise Failed("this clone is shallow; fetch the whole history first")
    changed = ("log", "--all", "--no-merges", "--diff-filter=ACMR", "--format=%H")
    expected = len(_git(*changed).splitlines())
    # Git refuses a folder of another owner, which a mounted one looks like.
    trust = (
        "GIT_CONFIG_COUNT=1",
        "GIT_CONFIG_KEY_0=safe.directory",
        "GIT_CONFIG_VALUE_0=/src",
        # Git writes scratch objects while it redoes a merge; the repository stays read-only.
        "GIT_OBJECT_DIRECTORY=/tmp",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES=/src/.git/objects",
    )
    code, output = _container(
        "gitleaks",
        "git",
        "/src",
        "--config=/src/.gitleaks.toml",
        # A comment beside a secret would hide it as well.
        "--ignore-gitleaks-allow",
        # remerge: of a merge, also what was typed while solving it, which no branch holds.
        "--log-opts=--all --diff-merges=remerge",
        "--redact",
        "--verbose",
        "--no-banner",
        "--no-color",
        mounts=[_sources()],
        env=trust,
        capture=True,
    )
    print(output)
    print(f"Commits with added or changed lines: {expected}")
    if code != 0:
        raise Failed("Gitleaks found a secret, or could not run")
    if problem := history_problem(output, expected=expected):
        raise Failed(problem)


# Code


def semgrep_findings(report: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The findings of high severity, which block, and all the others."""
    high: list[str] = []
    other: list[str] = []
    for result in report["results"]:
        severity = result["extra"]["severity"]
        text = f"{severity} {result['check_id']}: {result['path']}:{result['start']['line']}"
        (other if severity in ("INFO", "LOW", "WARNING", "MEDIUM") else high).append(text)
    return high, other


def semgrep() -> None:
    """Semgrep with the public rules; the rules are downloaded, the code stays here."""
    rules = ("p/python", "p/security-audit", "p/secrets", "p/dockerfile", "p/github-actions")
    OUT.mkdir(parents=True, exist_ok=True)
    report = OUT / "semgrep.json"
    report.unlink(missing_ok=True)
    code, _ = _container(
        "semgrep",
        "semgrep",
        "scan",
        "--metrics=off",
        "--disable-version-check",
        "--strict",
        *(f"--config={rule}" for rule in rules),
        "--json-output=/out/semgrep.json",
        mounts=[_sources(), f"{OUT}:/out"],
        env=(
            "SEMGREP_SEND_METRICS=off",
            "GIT_CONFIG_COUNT=1",
            "GIT_CONFIG_KEY_0=safe.directory",
            "GIT_CONFIG_VALUE_0=/src",
        ),
        network=True,
    )
    if code != 0:
        raise Failed("Semgrep could not run all its rules on all files")
    result = json.loads(report.read_text("utf-8"))
    scanned = result["paths"]["scanned"]
    high, other = semgrep_findings(result)
    print(f"Semgrep read {len(scanned)} files.")
    print(f"{len(high)} findings of high severity, {len(other)} of lower severity:")
    print(*high, *other, sep="\n")
    if not any(path.startswith("src/") for path in scanned):
        raise Failed("Semgrep did not read the sources")
    if high:
        raise Failed("Semgrep has findings of high severity")


def hadolint() -> None:
    """Hadolint on the Dockerfile."""
    code, _ = _container("hadolint", "hadolint", "/src/Dockerfile", mounts=[_sources()])
    if code != 0:
        raise Failed("Hadolint has findings, or could not run")


def actionlint() -> None:
    """Actionlint, with its shell check, on the workflows."""
    files = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    if not files:
        raise Failed("there is no workflow to check")
    names = [f".github/workflows/{file.name}" for file in files]
    code, _ = _container("actionlint", "-color=false", "-verbose", *names, mounts=[_sources()])
    if code != 0:
        raise Failed("actionlint has findings, or could not run")


# The image


def blocking(report: dict[str, Any]) -> list[str]:
    """The findings that stop a build: high or critical, and a fixed version exists."""
    found = []
    for match in filter(_is_serious, report["matches"]):
        vulnerability, package = match["vulnerability"], match["artifact"]
        if vulnerability["fix"]["state"] == "fixed":
            versions = ", ".join(vulnerability["fix"].get("versions", []))
            found.append(
                f"{vulnerability['id']} ({vulnerability['severity']}): {package['name']} "
                f"{package['version']}, fixed in {versions}"
            )
    return found


def _is_serious(match: dict[str, Any]) -> bool:
    return match["vulnerability"]["severity"].lower() in _BLOCKING


def unfixed(report: dict[str, Any]) -> list[str]:
    """High and critical findings that nobody has fixed, one line for each vulnerability.

    They do not stop a build, but each needs a written exception, or the nightly scan fails.
    """
    packages: dict[tuple[str, str, str], set[str]] = {}
    for match in filter(_is_serious, report["matches"]):
        vulnerability, package = match["vulnerability"], match["artifact"]
        state = vulnerability["fix"]["state"]
        if state != "fixed":
            found = (vulnerability["severity"], vulnerability["id"], state)
            packages.setdefault(found, set()).add(f"{package['name']} {package['version']}")
    # "Critical" comes before "High".
    return [
        f"{found} ({severity}, {state}): {', '.join(sorted(names))}"
        for (severity, found, state), names in sorted(packages.items())
    ]


def image_problem(report: dict[str, Any], *, needs_exceptions: bool) -> str | None:
    """Why these findings fail the scan, if they do."""
    if blocking(report):
        return "the image has vulnerabilities that can be fixed"
    if needs_exceptions and unfixed(report):
        return "the image has vulnerabilities without a fix and without a written exception"
    return None


def grype_problem(report: dict[str, Any]) -> str | None:
    """Why the report does not show that Grype looked at a system it knows."""
    if not isinstance(report.get("matches"), list):
        return "the report lists no matches, not even none"
    distribution = report.get("distro") or {}
    if not distribution.get("name") or not distribution.get("version"):
        return "Grype did not recognise the distribution, so it compared no system packages"
    database = report.get("descriptor", {}).get("db", {}).get("status", {})
    if database.get("valid") is not True or not database.get("built"):
        return "Grype had no valid vulnerability database"
    return None


def ignore_rules(ids: Sequence[str]) -> list[dict[str, str]]:
    """Rules that no longer apply once there is a fix, so the finding then blocks again."""
    return [
        {"vulnerability": found, "fix-state": state}
        for found in ids
        for state in ("not-fixed", "wont-fix", "unknown")
    ]


def _ignore_list() -> str:
    """The configuration of Grype, from the written exceptions."""
    ids = check_exceptions.ids_for("grype")
    if ids is None:
        raise Failed("security-exceptions.yml is not valid")
    # JSON is YAML.
    return json.dumps({"ignore": ignore_rules(ids)})


def _inventory(out: Path) -> None:
    code, _ = _container(
        "syft",
        "docker-archive:/out/image.tar",
        "--output=spdx-json=/out/sbom.spdx.json",
        mounts=[f"{out}:/out"],
        env=("SYFT_CHECK_FOR_APP_UPDATE=false",),
    )
    if code != 0:
        raise Failed("Syft could not list the packages")
    packages = json.loads((out / "sbom.spdx.json").read_text("utf-8"))["packages"]
    names = {package["name"] for package in packages}
    print(f"The image holds {len(packages)} packages.")
    if not {"bill-collector", "cryptography", "libc6"} <= names:
        raise Failed("the list of packages lacks what is certainly in the image")


def _database_mount() -> str:
    """Where Grype keeps its database between runs; it is several gigabytes."""
    # A folder of Windows is far too slow for it, so Docker keeps it there, in a volume.
    if sys.platform == "win32":
        return "bill-collector-grype-db:/db"
    folder = ROOT / ".nox" / "grype-db"
    folder.mkdir(parents=True, exist_ok=True)
    return f"{folder}:/db"


def _vulnerabilities(out: Path, *, needs_exceptions: bool) -> None:
    database = _database_mount()
    (out / "grype.yaml").write_text(_ignore_list(), "utf-8")
    code, _ = _container(
        "grype",
        "docker-archive:/out/image.tar",
        "--config=/out/grype.yaml",
        "--output=json",
        "--file=/out/grype.json",
        mounts=[f"{out}:/out", database],
        env=("GRYPE_DB_CACHE_DIR=/db", "GRYPE_CHECK_FOR_APP_UPDATE=false"),
        network=True,
    )
    if code != 0:
        raise Failed("Grype could not scan the image")
    report = json.loads((out / "grype.json").read_text("utf-8"))
    if problem := grype_problem(report):
        raise Failed(problem)
    distribution, database = report["distro"], report["descriptor"]["db"]["status"]
    print(
        f"Grype compared {distribution['name']} {distribution['version']} with its database "
        f"of {database['built']}."
    )
    serious = list(filter(_is_serious, report["matches"]))
    found = blocking(report)
    print(
        f"Grype: {len(report['matches'])} findings, {len(serious)} of them high or critical, "
        f"{len(found)} of those with a fix; {len(report.get('ignoredMatches') or [])} ignored "
        "by a written exception."
    )
    if waiting := unfixed(report):
        print("High or critical without a fix; each needs an entry in security-exceptions.yml:")
        print(*waiting, sep="\n")
    if found:
        print("High or critical with a fix:")
        print(*found, sep="\n")
    if problem := image_problem(report, needs_exceptions=needs_exceptions):
        raise Failed(problem)


def _start(tag: str, platform: str) -> None:
    """Start the image with a key file, and wait until it says it is healthy."""
    name = f"bc-scan-start-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory() as folder:
        key = Path(folder) / "key"
        key.write_bytes(base64.urlsafe_b64encode(secrets.token_bytes(32)) + b"\n")
        # Readable by the application's user in the container; this key protects nothing.
        key.chmod(0o644)
        _docker(
            "run",
            "--detach",
            "--name",
            name,
            "--platform",
            platform,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--tmpfs=/tmp",
            "--env",
            "BILL_COLLECTOR_PROVIDERS=none",
            "--volume",
            f"{key}:/run/secrets/bill_collector_key:ro",
            tag,
            capture=True,
        )
        try:
            _wait_until_healthy(name)
        finally:
            _docker("rm", "--force", "--volumes", name, capture=True)


def _wait_until_healthy(name: str) -> None:
    deadline = time.monotonic() + 240
    state = ""
    while time.monotonic() < deadline:
        query = "{{.State.Status}} {{.State.Health.Status}}"
        state = _docker("inspect", "--format", query, name, capture=True).strip()
        if state == "running healthy":
            print("The image starts and answers.")
            return
        if not state.startswith("running"):
            break
        time.sleep(2)
    print(_docker("logs", name, capture=True))
    raise Failed(f"the container did not become healthy, it is: {state}")


def image(platform: str, *, needs_exceptions: bool = False) -> None:
    """Build the image for one platform, list its packages, scan it and start it.

    With ``needs_exceptions`` a finding without a fix fails too, unless it is written down.
    """
    out = OUT / platform.replace("/", "-")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    tag = f"bc-scan-{secrets.token_hex(4)}:latest"
    _docker("buildx", "build", "--platform", platform, "--load", "--tag", tag, str(ROOT))
    try:
        _docker("save", "--output", str(out / "image.tar"), tag)
        _inventory(out)
        _vulnerabilities(out, needs_exceptions=needs_exceptions)
        _start(tag, platform)
    finally:
        _docker("image", "rm", "--force", tag, capture=True)
        (out / "image.tar").unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one check and return its exit code."""
    simple = {
        "secrets": secrets_in_history,
        "semgrep": semgrep,
        "hadolint": hadolint,
        "actionlint": actionlint,
    }
    parser = argparse.ArgumentParser(description="Run a check that needs Docker.")
    parser.add_argument("check", choices=[*simple, "image"])
    parser.add_argument("--platform", choices=["linux/amd64", "linux/arm64"], default="linux/amd64")
    parser.add_argument(
        "--needs-exceptions",
        action="store_true",
        help="fail on high and critical findings without a fix that have no written exception",
    )
    args = parser.parse_args(argv)
    try:
        if args.check == "image":
            image(args.platform, needs_exceptions=args.needs_exceptions)
        else:
            simple[args.check]()
    except Failed as error:
        print(f"{args.check}: {error}", file=sys.stderr)
        return 1
    print(f"{args.check}: passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
