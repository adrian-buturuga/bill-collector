"""The Docker image and compose.yaml, tried out in real containers.

Everything made here carries a name and a label of its own, and only that is removed again.
"""

import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bill_collector.vault import encode_key, generate_key

pytestmark = pytest.mark.image

ROOT = Path(__file__).parents[2]
RUN_ID = f"bill-collector-test-{secrets.token_hex(4)}"
LABEL = f"bill-collector-test={RUN_ID}"
CANARY = f"canary-{secrets.token_hex(16)}"
# /tmp, which compose.yaml keeps in memory.
MEMORY = "/" + "tmp"
CHOSEN = "correct horse battery"
KEY_PATH = "/run/secrets/bill_collector_key"


def docker(*args: str | Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a Docker command; both outputs of a container end up in ``stdout``."""
    if args[0] == "run":
        # No container of these tests may offer a real provider.
        args = ("run", "--env", "BILL_COLLECTOR_PROVIDERS=none", *args[1:])
    done = subprocess.run(
        [shutil.which("docker") or "docker", *map(str, args)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    assert not check or done.returncode == 0, done.stdout
    return done


def _docker_problem() -> str | None:
    if shutil.which("docker") is None:
        return "Docker is not installed"
    if docker("version", check=False).returncode != 0:
        return "the Docker engine is not running"
    if docker("compose", "version", check=False).returncode != 0:
        return "Docker Compose is not installed"
    return None


@pytest.fixture(scope="module", autouse=True)
def _docker_is_there() -> None:
    if problem := _docker_problem():
        pytest.skip(f"image tests need Docker: {problem}")


@pytest.fixture(scope="module")
def image(_docker_is_there: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """The image, built from a copy of the project with private files lying around in it."""
    context = tmp_path_factory.mktemp("context")
    for name in ("Dockerfile", ".dockerignore", "pyproject.toml", "uv.lock", "README.md"):
        shutil.copy(ROOT / name, context)
    shutil.copy(ROOT / "LICENSE", context)
    shutil.copytree(ROOT / "src", context / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for private in (
        ".env",
        "src/.env",
        "src/bill_collector/mine.key",
        "secrets/bill_collector.key",
        "data/bill-collector.db",
        "discovery-output/bills.json",
        ".git/config",
        "tests/test_x.py",
    ):
        (context / private).parent.mkdir(parents=True, exist_ok=True)
        (context / private).write_text(CANARY)
    tag = f"{RUN_ID}:latest"
    docker("build", "--label", LABEL, "--tag", tag, context)
    yield tag
    docker("image", "rm", "--force", tag)


class Installation:
    """compose.yaml as delivered, apart from the names and the port on this computer."""

    def __init__(self, folder: Path, image: str) -> None:
        self.project = f"{RUN_ID}-{secrets.token_hex(3)}"
        self.key = folder / "bill_collector.key"
        create_key(image, self.key)
        override = {
            "services": {
                "bill-collector": {
                    "image": image,
                    "labels": [LABEL],
                    "environment": {
                        "BILL_COLLECTOR_ENABLE_SIMULATED": "true",
                        "BILL_COLLECTOR_PROVIDERS": "none",
                    },
                }
            },
            "secrets": {"bill_collector_key": {"file": str(self.key)}},
            "volumes": {"data": {"labels": [LABEL]}},
        }
        self.override = folder / "override.yaml"
        # JSON is YAML, except for the tag that replaces the list of ports.
        text = json.dumps(override)[:-1]
        ports = '"labels": ["' + LABEL + '"], "ports": !override ["127.0.0.1::8080"]'
        self.override.write_text(text.replace(f'"labels": ["{LABEL}"]', ports, 1) + "}")

    def compose(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        files = ("--file", ROOT / "compose.yaml", "--file", self.override)
        return docker("compose", "--project-name", self.project, *files, *args, check=check)

    def start(self) -> None:
        up = ("up", "--detach", "--no-build", "--wait", "--wait-timeout", "90")
        done = self.compose(*up, check=False)
        assert done.returncode == 0, done.stdout + self.logs()

    def logs(self) -> str:
        return self.compose("logs", "--no-log-prefix").stdout

    @property
    def port(self) -> int:
        return int(self.compose("port", "bill-collector", "8080").stdout.rpartition(":")[2])

    def inspect(self) -> dict[str, Any]:
        container = self.compose("ps", "--all", "--quiet", "bill-collector").stdout.strip()
        found: dict[str, Any] = json.loads(docker("inspect", container).stdout)[0]
        return found

    def python(self, code: str) -> str:
        """Run something inside, as the application's user."""
        return self.compose("exec", "-T", "bill-collector", "python", "-c", code).stdout.strip()


def create_key(image: str, path: Path) -> None:
    """What compose.yaml tells the owner to do on this system."""
    user: tuple[str, ...] = ()
    if sys.platform != "win32":
        user = ("--user", f"{os.getuid()}:{os.getgid()}")
    keys = ("--volume", f"{path.parent}:/keys")
    docker(
        "run",
        "--rm",
        "--label",
        LABEL,
        *user,
        *keys,
        image,
        "create-key",
        "--out",
        f"/keys/{path.name}",
    )
    if sys.platform != "win32":
        chown = ("--entrypoint", "chown", image, "10001", f"/keys/{path.name}")
        docker("run", "--rm", "--label", LABEL, "--user", "0", *keys, *chown)


@pytest.fixture
def installation(image: str, tmp_path: Path) -> Iterator[Installation]:
    installation = Installation(tmp_path, image)
    yield installation
    installation.compose("down", "--volumes", "--timeout", "30")


def submit(client: httpx.Client, path: str, **fields: str) -> httpx.Response:
    """Fill in a form like a browser, which names the page it comes from."""
    found = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert found is not None
    headers = {"Origin": str(client.base_url).rstrip("/"), "Sec-Fetch-Site": "same-origin"}
    return client.post(path, data={"csrf_token": found[1], **fields}, headers=headers)


def set_up(client: httpx.Client, logs: str) -> None:
    token = re.search(r"^ {4}(\S{32})$", logs, re.MULTILINE)
    assert token is not None, "no setup token was printed"
    fields = {"password": CHOSEN, "password_repeat": CHOSEN}
    assert submit(client, "/setup", setup_token=token[1], **fields).status_code == 303


def test_compose_runs_it_restricted_and_healthy(installation: Installation) -> None:
    installation.start()
    found = installation.inspect()
    assert found["State"]["Health"]["Status"] == "healthy"
    host = found["HostConfig"]
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"] and not host["CapAdd"] and not host["Privileged"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert [Path(folder).name for folder in host["Tmpfs"]] == ["tmp"]
    assert host["RestartPolicy"]["Name"] == "unless-stopped"
    assert found["Config"]["StopTimeout"] == 30
    assert host["Memory"] == 512 * 1024 * 1024
    assert host["LogConfig"]["Config"] == {"max-file": "3", "max-size": "10m"}
    (published,) = host["PortBindings"]["8080/tcp"]
    assert published["HostIp"] == "127.0.0.1"
    writable = [mount["Destination"] for mount in found["Mounts"] if mount["RW"]]
    assert writable == ["/data"]

    status = installation.python("print(open('/proc/1/status').read())")
    values = dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)
    assert values["Uid"].split() == ["10001"] * 4 and values["Gid"].split() == ["10001"] * 4
    assert int(values["CapEff"], 16) == 0 and int(values["CapBnd"], 16) == 0
    assert values["NoNewPrivs"].strip() == "1"
    # Published on this computer only, so the warning would be wrong.
    assert "WARNING" not in installation.logs()


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1"])
def test_both_local_addresses_work_and_data_stays(installation: Installation, name: str) -> None:
    installation.start()
    url = f"http://{name}:{installation.port}"
    with httpx.Client(base_url=url, timeout=30) as client:
        set_up(client, installation.logs())
        assert submit(client, "/signin", password=CHOSEN).status_code == 303

    # What compose.yaml says about backups and commands beside the running application.
    backup = ("exec", "-T", "bill-collector", "bill-collector", "backup", "--out", "/data/b.db")
    assert installation.compose(*backup).returncode == 0
    reset = ("run", "--rm", "-T", "bill-collector", "reset-admin", "--yes")
    refused = installation.compose(*reset, check=False)
    assert refused.returncode == 2 and "already running" in refused.stdout

    started = time.monotonic()
    installation.compose("stop")
    assert time.monotonic() - started < 25
    assert installation.inspect()["State"]["ExitCode"] == 0
    assert "Stopped." in installation.logs()

    before = len(installation.logs())
    installation.start()
    assert "setup token" not in installation.logs()[before:]
    with httpx.Client(base_url=f"http://{name}:{installation.port}", timeout=30) as client:
        assert submit(client, "/signin", password=CHOSEN).status_code == 303


def test_the_key_can_be_replaced(installation: Installation, image: str, tmp_path: Path) -> None:
    """The steps in compose.yaml."""
    installation.start()
    # A stopped container would keep the old key file when started again.
    installation.compose("down")
    new = tmp_path / "new.key"
    create_key(image, new)
    mount = ("--volume", f"{new}:/run/secrets/new_key:ro")
    rotate = ("rotate-key", "--new-key-file", "/run/secrets/new_key", "--use-existing", "--yes")
    done = installation.compose("run", "--rm", "-T", *mount, "bill-collector", *rotate)
    assert "compose.yaml" in done.stdout
    text = installation.override.read_text()
    changed = text.replace(json.dumps(str(installation.key)), json.dumps(str(new)))
    assert changed != text
    installation.override.write_text(changed)
    installation.start()


@pytest.mark.parametrize("yes", [(), ("--yes",)])
def test_a_rotation_cannot_lose_the_key(installation: Installation, yes: tuple[str, ...]) -> None:
    """The new key would be gone with the container of this command."""
    installation.start()
    installation.compose("down")
    rotate = ("rotate-key", "--new-key-file", f"{MEMORY}/new.key", *yes)
    done = installation.compose("run", "--rm", "-T", "bill-collector", *rotate, check=False)
    assert done.returncode == 2
    assert "compose.yaml" in done.stdout and "Nothing was changed" in done.stdout
    # The mounted key is still the right one.
    installation.start()


@pytest.mark.parametrize("folder", [MEMORY, "/", "/run/secrets", "/data"])
def test_no_key_is_made_inside_a_container(image: str, folder: str) -> None:
    # As with "docker run" and without the restrictions of compose.yaml, so that writing works.
    run = ("run", "--rm", "--label", LABEL, "--user", "0", "--tmpfs", MEMORY)
    done = docker(*run, image, "create-key", "--out", f"{folder}/new.key", check=False)
    assert done.returncode == 2
    assert "Nothing was changed" in done.stdout


def test_a_folder_that_docker_made_is_explained(image: str, tmp_path: Path) -> None:
    folder = tmp_path / "bill_collector.key"
    folder.mkdir()
    run = ("run", "--rm", "--label", LABEL, "--volume", f"{folder}:{KEY_PATH}:ro")
    done = docker(*run, image, check=False)
    assert done.returncode == 2
    assert "Remove that empty folder" in done.stdout and "create-key" in done.stdout
    assert folder.is_dir()


def test_without_a_key_it_says_what_is_missing(image: str) -> None:
    done = docker("run", "--rm", "--label", LABEL, image, check=False)
    assert done.returncode == 2
    assert "BILL_COLLECTOR_KEY_FILE is missing" in done.stdout and "create-key" in done.stdout
    assert "Traceback" not in done.stdout


@pytest.fixture
def linux_file(image: str) -> Iterator[str]:
    """A volume, which keeps owners and modes on every system, unlike a folder of Windows."""
    name = f"{RUN_ID}-{secrets.token_hex(3)}"
    docker("volume", "create", "--label", LABEL, name)
    yield name
    docker("volume", "rm", name)


@pytest.mark.parametrize(("owner", "works"), [(1000, False), (10001, True)])
def test_a_key_file_of_another_user(image: str, linux_file: str, owner: int, works: bool) -> None:
    """On Linux the mounted key belongs to the owner of the file, not to the application."""
    write = (
        "import os, pathlib; path = pathlib.Path('/files/key'); "
        f"path.write_text({encode_key(generate_key())!r}); "
        f"path.chmod(0o600); os.chown(path, {owner}, {owner})"
    )
    root = ("run", "--rm", "--label", LABEL, "--user", "0", "--entrypoint", "python")
    docker(*root, "--volume", f"{linux_file}:/files", image, "-c", write)
    mount = f"type=volume,src={linux_file},volume-subpath=key,dst={KEY_PATH},readonly"
    name = f"{RUN_ID}-{secrets.token_hex(3)}"
    try:
        docker("run", "--detach", "--label", LABEL, "--name", name, "--mount", mount, image)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = json.loads(docker("inspect", name).stdout)[0]["State"]
            if not state["Running"] or state["Health"]["Status"] == "healthy":
                break
            time.sleep(0.5)
        told = docker("logs", name).stdout
        assert state["Running"] is works, told
        if not works:
            assert state["ExitCode"] == 2
            assert "cannot be read by this user (UID 10001)" in told and "compose.yaml" in told
        # The port of this container is not known to be private.
        assert "WARNING" in told
    finally:
        docker("rm", "--force", "--volumes", name)


def test_the_image_holds_nothing_private(image: str, tmp_path: Path) -> None:
    history = docker("history", "--no-trunc", "--format", "{{json .}}", image).stdout
    config = json.loads(docker("image", "inspect", image).stdout)[0]["Config"]
    for text in (history, json.dumps(config)):
        assert CANARY not in text
        assert not re.search(r"[A-Za-z0-9_-]{43}=", text)
    assert config["User"] == "10001:10001"
    # Every layer, including what a later one hides.
    archive = tmp_path / "image.tar"
    docker("save", "--output", archive, image)
    look = """
import gzip, io, pathlib, sys, tarfile
canary, bad, names = sys.argv[1].encode(), [], []
with tarfile.open('/image.tar') as outer:
    for member in outer:
        blob = outer.extractfile(member)
        if blob is None:
            continue
        data = blob.read()
        if data[:2] == b'\\x1f\\x8b':
            data = gzip.decompress(data)
        try:
            layer = tarfile.open(fileobj=io.BytesIO(data))
        except tarfile.TarError:
            bad += [member.name] if canary in data else []
            continue
        for item in layer:
            names.append(item.name)
            content = layer.extractfile(item) if item.isreg() else None
            if content is not None and canary in content.read():
                bad.append(item.name)
# The base image brings a copy of pip, which is not in the finished image any more.
names = [name for name in names if '/ensurepip/' not in name]
print(len(names), bad, [n for n in names if n.endswith(('.key', '/.env', '/uv', '.whl', '.db'))])
"""
    run = ("run", "--rm", "--label", LABEL, "--volume", f"{archive}:/image.tar:ro", "--user", "0")
    told = docker(*run, "--entrypoint", "python", image, "-c", look, CANARY).stdout.split(" ", 1)
    assert int(told[0]) > 1000
    assert told[1].strip() == "[] []"


def test_the_image_has_no_build_tools(image: str) -> None:
    look = (
        "import importlib.util as i, os, shutil, sys; "
        "print([n for n in ('pip', 'uv', 'gcc', 'git') if shutil.which(n)], "
        "[n for n in ('pip', 'ensurepip', 'hatchling', 'pytest', 'nox') if i.find_spec(n)], "
        "os.path.exists('/build'), os.access(sys.prefix, os.W_OK))"
    )
    run = ("run", "--rm", "--label", LABEL, "--entrypoint", "python", image, "-c", look)
    assert docker(*run).stdout.strip() == "[] [] False False"


def documented(heading: str, after: str = "") -> list[list[str]]:
    """The Docker commands in docs/backup.md below this heading, one list of words each."""
    page = (ROOT / "docs" / "backup.md").read_text("utf-8")
    section = re.split(r"\n##+ ", page.partition(f"\n{heading}\n")[2])[0]
    section = section[section.index(after) :]
    found = re.findall(r"^```sh\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
    lines = "".join(found).splitlines()
    return [shlex.split(line) for line in lines if line.startswith("docker ")]


class Steps:
    """Runs documented commands, with the names of this test and nobody to type "yes"."""

    def __init__(self, installation: Installation, image: str, folder: Path) -> None:
        self.installation = installation
        self.names = {
            "bill-collector:local": image,
            "bill-collector_data:/data": f"{installation.project}_data:/data",
            "${PWD}:/restore:ro": f"{folder.as_posix()}:/restore:ro",
        }

    def run(self, words: list[str], **changes: str) -> str:
        words = [self.names.get(word, changes.get(word, word)) for word in words]
        if words[1] == "run":
            return docker("run", "--label", LABEL, *words[2:]).stdout
        if words[2:4] == ["up", "-d"]:
            # The same, and waiting until it answers.
            self.installation.start()
            return ""
        if words[2] == "run":
            words.insert(3, "-T")
            if "restore" in words or "reset-credentials" in words:
                words.append("--yes")
        done = self.installation.compose(*words[2:], check=False)
        assert done.returncode in (0, 2), done.stdout
        return done.stdout

    def inside(self, script: str) -> str:
        data = ("--volume", f"{self.installation.project}_data:/data", "--entrypoint", "sh")
        image = self.names["bill-collector:local"]
        return docker("run", "--rm", "--label", LABEL, *data, image, "-c", script).stdout


def signs_in(installation: Installation) -> bool:
    with httpx.Client(base_url=f"http://localhost:{installation.port}", timeout=30) as client:
        return submit(client, "/signin", password=CHOSEN).status_code == 303


def test_the_restore_steps_in_docker(
    installation: Installation, image: str, tmp_path: Path
) -> None:
    steps = Steps(installation, image, tmp_path)
    installation.start()
    with httpx.Client(base_url=f"http://localhost:{installation.port}", timeout=30) as client:
        set_up(client, installation.logs())
    backup = ("bill-collector", "backup", "--out", "/data/backup.db")
    installation.compose("exec", "-T", "bill-collector", *backup)
    copy = tmp_path / "backup-2026-01-31.db"
    installation.compose("cp", "bill-collector:/data/backup.db", str(copy))
    stat = "stat -c '%u %a' /data/bill-collector.db"

    restoring = documented("## Restore", after="Docker (Windows and Linux), in the folder")
    assert len(restoring) == 6
    said = "".join(map(steps.run, restoring))
    assert "Restored." in said and signs_in(installation)
    assert steps.inside(stat).strip() == "10001 600"
    listing = steps.inside("ls -A /data")
    assert "restore-from" not in listing and ".restore-" not in listing
    [kept] = re.findall(r"bill-collector\.before-restore-\w+\.db", listing)

    back = documented("### Back to the data from before the restore", after="Docker (")
    placeholder = "/data/bill-collector.before-restore-20260131T120000Z.db"
    installation.compose("down")
    said = "".join(steps.run(words, **{placeholder: f"/data/{kept}"}) for words in back[1:])
    assert "Restored." in said
    installation.start()

    # Refused while the application runs in another container.
    installation.start()
    running = ("run", "--rm", "-T", "bill-collector", "restore", f"/data/{kept}", "--yes")
    refused = installation.compose(*running, check=False)
    assert refused.returncode == 2 and "already running" in refused.stdout
    assert "Restored." not in refused.stdout

    # A backup whose key is gone.
    installation.compose("down")
    new = tmp_path / "new.key"
    create_key(image, new)
    text = installation.override.read_text()
    changed = text.replace(json.dumps(str(installation.key)), json.dumps(str(new)))
    assert changed != text
    installation.override.write_text(changed)
    said = "".join(map(steps.run, restoring[:4]))
    assert "does not match" in said and "Restored." not in said
    gone = documented("### A backup whose key is gone", after="Docker (Windows and Linux)")
    assert len(gone) == 6
    said = "".join(map(steps.run, gone))
    assert "Restored." in said and signs_in(installation)
    assert "restore-from" not in steps.inside("ls -A /data")

    # An empty installation.
    installation.compose("down", "--volumes")
    installation.override.write_text(text)
    said = "".join(map(steps.run, restoring))
    assert "Restored." in said and "no database" in said and signs_in(installation)
