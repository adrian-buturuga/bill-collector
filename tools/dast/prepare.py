"""Runs inside the container that is scanned: sets it up, or checks it after the scan.

``python - TOKEN < prepare.py`` prints as JSON what the scanners need. With ``after`` in place of
the token it says whether the session still works, and how many households there are. It uses only
what is in the image, so the description of the pages belongs to exactly that image.
"""

import json
import re
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bill_collector.config import Settings
from bill_collector.connectors.registry import Registry
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.storage.repo import Repo, open_database
from bill_collector.vault import Vault, generate_key
from bill_collector.web.app import Services, create_app

# Kept in the container's memory between the two calls.
_KEPT = Path(tempfile.gettempdir()) / "dast.json"
_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
_FORM = "application/x-www-form-urlencoded"


def _now() -> datetime:
    return datetime.now(UTC)


def _client(cookie: str = "") -> httpx.Client:
    headers = {"host": "target:8080", **({"cookie": cookie} if cookie else {})}
    return httpx.Client(base_url="http://127.0.0.1:8080", headers=headers, trust_env=False)


def _csrf(client: httpx.Client, path: str) -> str:
    found = _CSRF.search(client.get(path).text)
    if found is None:
        raise SystemExit(f"{path} has no form")
    return found[1]


def _submit(client: httpx.Client, path: str, page: str, **fields: str) -> httpx.Response:
    answer = client.post(path, data={"csrf_token": _csrf(client, page), **fields})
    if answer.status_code != 303:
        raise SystemExit(f"{path} answered {answer.status_code}")
    return answer


def _ids(client: httpx.Client, pattern: str, path: str = "/accounts") -> list[str]:
    return list(dict.fromkeys(re.findall(pattern, client.get(path).text)))


def _fill(client: httpx.Client) -> dict[str, list[str]]:
    """Two households, an account with bills, and one that waits for a code."""
    for name in ("Home", "Cabin"):
        _submit(client, "/households", "/accounts", name=name)
    households = _ids(client, r'action="/households/([^/"]+)/delete"')
    for connector in ("simulated", "simulated_sms"):
        fields = {"connector": connector, "household": households[0], "label": connector}
        page = _submit(client, "/accounts", "/accounts", **fields).headers["location"]
        found = re.search(r'name="step" value="([^"]+)"', client.get(page).text)
        if found is None:
            raise SystemExit("the sign-in form has no step")
        secret = {"step": found[1], "field_username": "somebody", "field_password": "invented"}
        _submit(client, page, page, **secret, field_scenario="multi_address")
    accounts = _ids(client, r'href="/accounts/([^/"]+)/delete"')
    for _ in range(100):
        locations = _ids(client, r'action="/accounts/[^/"]+/locations/([^/"]+)"')
        bills = _ids(client, r'action="/bills/([^/"]+)/paid"', "/")
        if locations and bills:
            ids = {"household_id": households, "account_id": accounts, "location_id": locations}
            return ids | {"bill_id": bills}
        time.sleep(0.2)
    raise SystemExit("the first check brought no bills")


def _description(ids: dict[str, list[str]], tokens: dict[str, str]) -> dict[str, Any]:
    """The OpenAPI file, with values that lead past the first checks of a page."""
    folder = Path(tempfile.mkdtemp())
    repo, registry = Repo(open_database(folder)), Registry(enable_simulated=True)
    vault = Vault(repo, generate_key(), _now)
    runner = Runner(repo, vault, registry, _now)
    settings = Settings()
    window = (settings.window_start, settings.window_end)
    scheduler = Scheduler(runner, repo, registry, _now, window=window)
    services = Services(repo, vault, registry, runner, scheduler, _now)
    found = create_app(settings, services, describe=True).openapi()
    # It would end the session of the scan.
    del found["paths"]["/signout"]
    schemas = found["components"]["schemas"]
    for path, operations in found["paths"].items():
        for method, operation in operations.items():
            for parameter in operation.get("parameters", []):
                if known := ids.get(parameter["name"]):
                    parameter["schema"] = {"anyOf": [{"enum": known}, {"type": "string"}]}
                    parameter["example"] = known[0]
            if method == "post":
                _add_token(operation, schemas, tokens.get(path, tokens[""]), ids)
    return dict(found)


def _add_token(
    operation: dict[str, Any], schemas: dict[str, Any], token: str, ids: dict[str, list[str]]
) -> None:
    body = operation.setdefault("requestBody", {"content": {_FORM: {"schema": {}}}})
    body["required"] = True
    holder = body["content"][_FORM]
    name = holder["schema"].get("$ref", "").rpartition("/")[2]
    schema = json.loads(json.dumps(schemas.get(name, {"type": "object"})))
    fields = schema.setdefault("properties", {})
    fields["csrf_token"] = {"type": "string", "enum": [token]}
    schema["required"] = ["csrf_token"]
    if "household" in fields:
        fields["household"] = {"anyOf": [{"enum": ids["household_id"]}, {"type": "string"}]}
    if "paid" in fields:
        fields["paid"] = {"anyOf": [{"enum": ["0", "1"]}, {"type": "string"}]}
    if "connector" in fields:
        fields["connector"] = {"enum": ["simulated", "simulated_sms", "other"]}
    if not name:
        # These read the form themselves, so the application cannot describe them.
        for field in ("step", "reply", "field_username", "field_password", "field_scenario"):
            fields[field] = {"type": "string"}
    holder["schema"] = schema


def before(setup_token: str) -> dict[str, Any]:
    """Choose a password, sign in, add data; returns what the scanners need."""
    chosen = "an invented password"
    with _client() as client:
        secret = {"setup_token": setup_token, "password": chosen, "password_repeat": chosen}
        _submit(client, "/setup", "/setup", **secret)
        _submit(client, "/signin", "/signin", password=chosen)
        ids = _fill(client)
        cookies = dict(client.cookies)
    with _client() as visitor:
        # For the sign-in form, which has a token of its own.
        form = _csrf(visitor, "/signin")
        cookies |= dict(visitor.cookies)
    cookie = "; ".join(f"{name}={value}" for name, value in cookies.items())
    with _client(cookie) as client:
        tokens = {"": _csrf(client, "/accounts"), "/signin": form, "/setup": form}
    _KEPT.write_text(cookie)
    return {"cookie": cookie, "openapi": _description(ids, tokens)}


def after() -> dict[str, Any]:
    """Whether the session of the scan is still good, and what the scan has left behind."""
    with _client(_KEPT.read_text()) as client:
        page = client.get("/accounts", timeout=60)
        households = set(re.findall(r'action="/households/([^/"]+)/delete"', page.text))
    return {"signed_in": 'action="/signout"' in page.text, "households": len(households)}


if __name__ == "__main__":
    print(json.dumps(after() if sys.argv[1] == "after" else before(sys.argv[1])))
