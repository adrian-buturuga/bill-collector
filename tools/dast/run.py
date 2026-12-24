"""Scans the running application, signed in, with OWASP ZAP and with Schemathesis (Docker).

``nox -s dast`` builds the image and starts it twice, once for each scanner, with
invented data and the invented provider. Each pair has a network of its own without a way out, so
nothing else can be reached. The results are in ``build/dast``. Everything started is removed.

It fails on a finding of high risk, on one of medium risk without an entry in
``security-exceptions.yml``, on an error of the application, and on a scan that does not
show that it got through to the pages behind the sign-in.
"""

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
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import check_exceptions
import judge
from scan import ROOT, Failed, tool_image

OUT = ROOT / "build" / "dast"
_SITE = "http://target:8080"
_TIME_LIMIT = 1800
# Left out by ZAP: these would end the session or delete what is still to be scanned.
_LEFT_OUT = (r"/signout.*", r"/accounts/[^/]+/delete.*")
_PAGES = ("/", "/bills", "/accounts", "/health", "/settings", "/accounts/{account_id}/signin")
# ZAP tries this rule in Firefox, for a quarter of an hour. The pages have no script of their own.
_NO_BROWSER = {"id": 40026, "name": "DOM XSS", "threshold": "off"}
# A false alarm, for one field or another: the throttle answers later attempts otherwise than the
# first, which this rule takes for the effect of its condition. No query gets anything from this
# form. The other rules for SQL are made for other databases than SQLite, and the throttle stops
# most of their attempts, so ZAP does not guard this form. What does is in the default gate: Ruff
# S608 and Bandit B608 refuse SQL put together from text. See docs/security/2026-m1-review.md.
_FALSE_ALARMS = [
    {
        "ruleId": 40018,
        "newRisk": "False Positive",
        "url": f"{_SITE}/signin.*",
        "urlRegex": True,
    }
]
# The log says what each rule did; the report does not.
_ZAP = (
    "zap.sh -cmd -silent -autorun /out/plan.yaml; code=$?; "
    "cp /home/zap/.ZAP/zap.log /out/zap.log; exit $code"
)


def _docker(*args: str, given: str | None = None, check: bool = True) -> str:
    """Run a command and return what it prints."""
    done = subprocess.run(
        [shutil.which("docker") or "docker", *args],
        input=given or "",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        timeout=_TIME_LIMIT,
        check=False,
    )
    if check and done.returncode != 0:
        raise Failed(f"docker {args[0]} ended with exit code {done.returncode}:\n{done.stdout}")
    return done.stdout


class Target:
    """One running instance on a network without a way out."""

    def __init__(self, name: str, out: Path) -> None:
        """``out`` is the folder that the scanner sees as well."""
        self.name = name
        self.out = out
        self.network = f"{name}-net"

    def prepare(self, argument: str) -> dict[str, Any]:
        """Run prepare.py inside."""
        script = (Path(__file__).parent / "prepare.py").read_text("utf-8")
        said = _docker("exec", "--interactive", self.name, "python", "-", argument, given=script)
        found: dict[str, Any] = json.loads(said.splitlines()[-1])
        return found

    def setup_token(self) -> str:
        """The token that the application prints when it is ready."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            found = re.search(r"setup token:\s+(\S{32})\s", _docker("logs", self.name))
            if found:
                return found[1]
            time.sleep(0.5)
        raise Failed(f"the application did not start:\n{_docker('logs', self.name)}")

    def scanner(self, name: str, *command: str, options: tuple[str, ...] = ()) -> str:
        """Run a scanner beside the application, with its folder as /out."""
        limits = ("--memory", "4g", "--cpus", "4")
        args = ("run", "--rm", "--name", f"{self.name}-scanner", "--network", self.network)
        volume = ("--volume", f"{self.out}:/out")
        said = _docker(*args, *limits, *volume, *options, tool_image(name), *command)
        (self.out / "scanner.log").write_text(said, "utf-8")
        return said


@contextmanager
def _target(image: str, name: str) -> Iterator[Target]:
    """The application with the restrictions of compose.yaml."""
    out = OUT / name
    out.mkdir(parents=True)
    # The scanners run as users of their own.
    out.chmod(0o777)
    target = Target(f"bc-dast-{name}-{secrets.token_hex(4)}", out)
    with tempfile.TemporaryDirectory() as folder:
        key = Path(folder) / "key"
        key.write_bytes(base64.urlsafe_b64encode(secrets.token_bytes(32)) + b"\n")
        # Readable by the application's user in the container; this key protects nothing.
        key.chmod(0o644)
        # No way out, and nothing else is on it.
        _docker("network", "create", "--internal", target.network)
        restrictions = (
            *("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true"),
            *("--memory=512m", "--cpus=2", "--tmpfs=/tmp:size=64m,mode=1777,noexec,nosuid,nodev"),
        )
        settings = (
            "BILL_COLLECTOR_ENABLE_SIMULATED=true",
            # The attacks fill in the forms: they must never reach a real provider.
            "BILL_COLLECTOR_PROVIDERS=none",
            f"BILL_COLLECTOR_PUBLIC_URL={_SITE}",
        )
        environment = [part for setting in settings for part in ("--env", setting)]
        network = ("--network", target.network, "--network-alias", "target")
        volume = ("--volume", f"{key}:/run/secrets/bill_collector_key:ro")
        run = ("run", "--detach", "--name", target.name, *network, *restrictions)
        try:
            _docker(*run, *environment, *volume, image)
            yield target
        finally:
            _docker("rm", "--force", "--volumes", f"{target.name}-scanner", check=False)
            _docker("rm", "--force", "--volumes", target.name, check=False)
            _docker("network", "rm", target.network, check=False)


def _read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise Failed(f"there is no result in {path.name}")
    found: dict[str, Any] = json.loads(path.read_text("utf-8"))
    return found


def _operations(description: dict[str, Any]) -> list[tuple[str, str]]:
    """All pages and changes that need a session."""
    public = ("/healthz", "/setup", "/signin")
    return [
        (method.upper(), path)
        for path, operations in description["paths"].items()
        for method in operations
        if path not in public
    ]


def _judge(
    target: Target, har: dict[str, Any], wanted: list[tuple[str, str]], proven: list[list[str]]
) -> dict[str, Any]:
    """What holds for both scanners. Returns what the application says at the end."""
    if missed := judge.not_reached(har, wanted):
        raise Failed(f"nothing got through, signed in, to: {', '.join(missed)}")
    if missed := judge.not_shown(har, proven):
        raise Failed(f"nothing shows that these changes work: {', '.join(missed)}")
    if errors := judge.server_errors(har):
        raise Failed(f"the application failed at: {', '.join(errors)}")
    if errors := judge.log_problems(_docker("logs", target.name)):
        raise Failed("the application reported errors:\n" + "\n".join(errors))
    after = target.prepare("after")
    if not after["signed_in"]:
        raise Failed("the session of the scan did not last until its end")
    return after


def _refusals(har: dict[str, Any], wanted: list[tuple[str, str]], proven: list[list[str]]) -> str:
    """What the scanner itself never brought about, and what nobody did."""
    refused = judge.only_refused(har, wanted)
    known = {" ".join(change) for change in proven}
    never = [change for change in refused if change not in known]
    return (
        f"  answered only with refusals, or without a visible effect: {', '.join(refused) or '-'}\n"
        f"  of these, not made with valid input before the scan either: {', '.join(never) or '-'}"
    )


def _plan(cookie: str) -> dict[str, Any]:
    """The automation file of ZAP."""
    context = {
        "name": "app",
        "urls": [_SITE],
        "includePaths": [f"{_SITE}.*"],
        "excludePaths": [_SITE + path for path in _LEFT_OUT],
    }
    session = {
        "description": "session",
        "matchType": "req_header",
        "matchString": "Cookie",
        "matchRegex": False,
        "replacementString": cookie,
    }
    api = {"apiFile": "/out/openapi.json", "targetUrl": _SITE, "context": "app"}
    har = {"context": "app", "type": "har", "source": "all", "fileName": "/out/requests.har"}
    report = {"template": "traditional-json", "reportDir": "/out", "reportFile": "zap"}
    return {
        "env": {"contexts": [context], "parameters": {"failOnError": True}},
        "jobs": [
            {"type": "replacer", "parameters": {"deleteAllRules": True}, "rules": [session]},
            {
                "type": "alertFilter",
                "parameters": {"deleteGlobalAlerts": True},
                "alertFilters": _FALSE_ALARMS,
            },
            {"type": "openapi", "parameters": api},
            {"type": "spider", "parameters": {"context": "app", "url": _SITE}},
            {"type": "passiveScan-wait", "parameters": {}},
            {
                "type": "activeScan",
                "parameters": {"context": "app", "threadPerHost": 4},
                "policyDefinition": {"rules": [_NO_BROWSER]},
            },
            {"type": "passiveScan-wait", "parameters": {}},
            {"type": "export", "parameters": har},
            {"type": "report", "parameters": report},
        ],
    }


def zap(image: str) -> str:
    """The active scan of OWASP ZAP, over every page and form."""
    with _target(image, "zap") as target:
        given = target.prepare(target.setup_token())
        (target.out / "openapi.json").write_text(json.dumps(given["openapi"]), "utf-8")
        # JSON is YAML.
        (target.out / "plan.yaml").write_text(json.dumps(_plan(given["cookie"])), "utf-8")
        said = target.scanner("zap", "sh", "-c", _ZAP)
        if "Automation plan succeeded!" not in said:
            raise Failed(f"ZAP did not finish its plan:\n{said[-3000:]}")
        report, har = _read(target.out / "zap.json"), _read(target.out / "requests.har")
        changes = [("POST", "/households"), ("POST", "/accounts"), ("POST", "/settings")]
        wanted = [("GET", path) for path in _PAGES] + changes
        after = _judge(target, har, wanted, given["proven"])
        rules, sent = judge.attacks((target.out / "zap.log").read_text("utf-8"))
        if rules < 20 or sent < 5000:
            raise Failed(f"the active scan ran {rules} rules with only {sent} requests")
        # Attacks, not only links, got through: they left households with strange names.
        if after["households"] < 10:
            raise Failed(f"the attacks left only {after['households']} households")
        excused = check_exceptions.ids_for("zap")
        if excused is None:
            raise Failed("security-exceptions.yml is not valid")
        blocking, other = judge.alerts(report, excused)
        if judge.scanned_sites(report) != [_SITE]:
            raise Failed(f"ZAP reports on {judge.scanned_sites(report)} instead of {_SITE}")
        # Hundreds of megabytes.
        (target.out / "requests.har").unlink()
    lines = [
        f"ZAP: {rules} rules sent {sent} requests, signed in",
        f"ZAP: {len(blocking)} findings that fail the scan, {len(other)} others",
    ]
    if blocking:
        raise Failed("\n".join([*lines, *blocking, *other]))
    return "\n".join([*lines, *other])


def schemathesis(image: str) -> str:
    """Invented and broken input for every operation, from the description of the pages."""
    with _target(image, "schemathesis") as target:
        given = target.prepare(target.setup_token())
        (target.out / "openapi.json").write_text(json.dumps(given["openapi"]), "utf-8")
        options = (
            *("run", "/out/openapi.json", "--checks=not_a_server_error", "--max-examples=100"),
            *("--phases=examples,coverage,fuzzing", "--max-redirects=0", "--continue-on-failure"),
            *("--generation-database=none", "--no-color", "--coverage-no-report"),
            *("--report=har", "--report-har-path=/out/requests.har"),
        )
        header = ("--url", _SITE, "--header", f"Cookie: {given['cookie']}")
        # What it writes belongs to whoever started it.
        user = "0"
        if sys.platform != "win32":
            user = f"{os.getuid()}:{os.getgid()}"
        folder = ("--user", user, "--env", "HOME=/out", "--workdir", "/out")
        said = target.scanner("schemathesis", *options, *header, options=folder)
        har = _read(target.out / "requests.har")
        wanted = _operations(given["openapi"])
        _judge(target, har, wanted, given["proven"])
        refusals = _refusals(har, wanted, given["proven"])
        summary = re.search(r"\d+ generated.*", said)
        if summary is None:
            raise Failed(f"Schemathesis gave no summary:\n{said[-3000:]}")
    lines = f"Schemathesis: {summary[0]}; {len(wanted)} operations answered, signed in"
    return f"{lines}\n{refusals}"


def main() -> int:
    """Build the image, scan it with both at the same time, and say how it went."""
    shutil.rmtree(OUT, ignore_errors=True)
    image = f"bc-dast-{secrets.token_hex(4)}:latest"
    failed = False
    try:
        _docker("buildx", "build", "--load", "--tag", image, str(ROOT))
        with ThreadPoolExecutor() as pool:
            for job in [pool.submit(check, image) for check in (zap, schemathesis)]:
                try:
                    print(job.result())
                except (Failed, subprocess.TimeoutExpired, ValueError, KeyError) as error:
                    failed = True
                    print(f"FAILED: {error}", file=sys.stderr)
    except Failed as error:
        failed = True
        print(f"FAILED: {error}", file=sys.stderr)
    finally:
        _docker("image", "rm", "--force", image, check=False)
    print("dast: failed" if failed else "dast: passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
