"""Builds the wheel, installs it into an empty environment with the locked versions, and uses it.

``python tools/smoke.py`` needs uv, which ``uv run`` names in the variable ``UV``.
"""

import http.client
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _run(*command: str | Path) -> str:
    done = subprocess.run(
        [str(part) for part in command],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if done.returncode != 0:
        print(done.stdout, done.stderr, sep="\n")
        raise SystemExit(f"{Path(str(command[0])).name} ended with exit code {done.returncode}")
    return done.stdout


def _install(folder: Path) -> Path:
    """Returns the installed command."""
    uv = os.environ.get("UV") or shutil.which("uv")
    if uv is None:
        raise SystemExit("uv was not found; start this through 'uv run'")
    _run(uv, "build", "--wheel", "--out-dir", folder / "dist")
    wanted = folder / "requirements.txt"
    export = ("export", "--locked", "--no-dev", "--no-emit-project")
    _run(uv, *export, "--output-file", wanted)
    environment = folder / "venv"
    _run(uv, "venv", "--python", sys.executable, environment)
    scripts = environment / ("Scripts" if sys.platform == "win32" else "bin")
    python = scripts / ("python.exe" if sys.platform == "win32" else "python")
    install = (uv, "pip", "install", "--python", python)
    _run(*install, "--require-hashes", "--requirements", wanted)
    (wheel,) = (folder / "dist").glob("*.whl")
    _run(*install, "--no-deps", wheel)
    return scripts / ("bill-collector.exe" if sys.platform == "win32" else "bill-collector")


def _serves(command: Path, folder: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    _run(command, "create-key", "--out", folder / "key")
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith("BILL_COLLECTOR_")
    }
    environment |= {
        "BILL_COLLECTOR_DATA_DIR": str(folder / "data"),
        "BILL_COLLECTOR_KEY_FILE": str(folder / "key"),
        "BILL_COLLECTOR_PORT": str(port),
        # A check of the installation must never reach a real provider.
        "BILL_COLLECTOR_PROVIDERS": "none",
    }
    with (folder / "output.txt").open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            [str(command), "serve"],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait(process, port)
        except SystemExit:
            print((folder / "output.txt").read_text("utf-8", errors="replace"))
            raise
        finally:
            process.kill()
            process.wait(timeout=30)


def _answers(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/healthz")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _wait(process: "subprocess.Popen[bytes]", port: int) -> None:
    deadline = time.monotonic() + 60
    while process.poll() is None and time.monotonic() < deadline:
        if _answers(port):
            return
        time.sleep(0.2)
    raise SystemExit("the installed application did not answer")


def main() -> int:
    """Build, install, start and stop."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        folder = Path(name)
        command = _install(folder)
        print("bill-collector", _run(command, "--version").strip())
        _serves(command, folder)
    print("The wheel installs and serves.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
