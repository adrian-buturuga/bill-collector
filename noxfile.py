"""Local quality gate: ``python -m uv run nox``.

Sessions run in the already active environment and do not depend on each other,
so they can also be run one by one or in parallel.

CI runs these same sessions. Those not in the default gate need Docker or take long:
``python -m uv run nox -s secrets semgrep hadolint actionlint scan image wheel``.
``dast`` attacks a throwaway instance; it is part of the security review of each milestone.
"""

import sys
from pathlib import Path

import nox

nox.options.default_venv_backend = "none"
nox.options.sessions = ["lint", "types", "tests", "security", "docs"]

PACKAGE = Path("src/bill_collector")

# Parts held to a higher coverage limit, checked once they exist.
CRITICAL = {
    PACKAGE / "vault.py": "*/bill_collector/vault.py",
    PACKAGE / "domain": "*/bill_collector/domain/*",
}


def _module(session: nox.Session, *args: str) -> None:
    """Run a tool with this interpreter, so nothing has to be on PATH."""
    session.run(sys.executable, "-m", *args)


@nox.session
def lint(session: nox.Session) -> None:
    """Check lint rules, complexity and formatting."""
    _module(session, "ruff", "check", ".")
    _module(session, "ruff", "format", "--check", ".")


@nox.session
def types(session: nox.Session) -> None:
    """Type-check in strict mode."""
    _module(session, "mypy")


@nox.session
def tests(session: nox.Session) -> None:
    """Run the tests and enforce the coverage limits."""
    _module(session, "pytest", "--cov", "--cov-fail-under=85")
    for path, pattern in CRITICAL.items():
        if path.exists():
            _module(session, "coverage", "report", f"--include={pattern}", "--fail-under=95")


@nox.session
def image(session: nox.Session) -> None:
    """Build the Docker image and test it in containers.

    Not part of the default gate: it needs Docker, downloads the base image and the
    dependencies, and takes minutes.
    """
    _module(session, "pytest", "tests/image", "-m", "image", "-rs")


@nox.session
def security(session: nox.Session) -> None:
    """Scan the code and the dependencies for known security problems."""
    sources = [name for name in ("src", "tools") if Path(name).is_dir()]
    _module(session, "bandit", "--recursive", "--severity-level", "medium", *sources)
    # Fails on an exception that is incomplete or has expired, also one for the image.
    session.run(sys.executable, "tools/check_exceptions.py")
    session.run(sys.executable, "tools/audit.py")


@nox.session
def docs(session: nox.Session) -> None:
    """Build the documentation, treating warnings as errors."""
    _module(session, "mkdocs", "build", "--strict")


@nox.session
def secrets(session: nox.Session) -> None:
    """Scan the whole Git history for secrets (Docker)."""
    session.run(sys.executable, "tools/scan.py", "secrets")


@nox.session
def semgrep(session: nox.Session) -> None:
    """Static analysis with Semgrep (Docker)."""
    session.run(sys.executable, "tools/scan.py", "semgrep")


@nox.session
def hadolint(session: nox.Session) -> None:
    """Lint the Dockerfile (Docker)."""
    session.run(sys.executable, "tools/scan.py", "hadolint")


@nox.session
def actionlint(session: nox.Session) -> None:
    """Lint the GitHub workflows (Docker)."""
    session.run(sys.executable, "tools/scan.py", "actionlint")


@nox.session
def scan(session: nox.Session) -> None:
    """Build the image, list its packages, scan and start it (Docker).

    For another processor: ``nox -s scan -- --platform linux/arm64``.
    """
    session.run(sys.executable, "tools/scan.py", "image", *session.posargs)


@nox.session
def wheel(session: nox.Session) -> None:
    """Build the wheel, install it into an empty environment and start it."""
    session.run(sys.executable, "tools/smoke.py")


@nox.session
def dast(session: nox.Session) -> None:
    """Attack a throwaway instance with ZAP and Schemathesis, signed in (Docker)."""
    session.run(sys.executable, "tools/dast/run.py", env={"PYTHONPATH": "tools"})
