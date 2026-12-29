"""Runs inside the container that is scanned: sets it up, or checks it after the scan.

``python - TOKEN < prepare.py`` prints as JSON what the scanners need. With ``after`` in place of
the token it says whether the session still works, and how many households there are. It uses only
what is in the image, so the description of the pages belongs to exactly that image.

Before the scan it makes every main change once with valid input, and looks whether it happened. A
scanner seldom gets that far by itself.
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

from bill_collector.attempts import Attempts
from bill_collector.config import Settings
from bill_collector.connectors.registry import Registry
from bill_collector.domain.bills import LocationFacts
from bill_collector.runner import Runner
from bill_collector.scheduler import Scheduler
from bill_collector.storage.repo import Repo, RunOutcome, open_database
from bill_collector.vault import Vault, generate_key
from bill_collector.web.app import Services, create_app

# Kept in the container's memory between the two calls.
_KEPT = Path(tempfile.gettempdir()) / "dast.json"
_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
_SPARE = "Spare"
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


def _must(happened: object, what: str) -> None:
    if not happened:
        raise SystemExit(f"this change did not work: {what}")


_SIMULATED = ("simulated", "simulated_sms", "simulated_codes", "simulated_paste")


def not_simulated(page: str) -> list[str]:
    """The providers that the page offers for a new account and that are not invented."""
    found = re.search(r'<select id="connector" name="connector">(.*?)</select>', page, re.DOTALL)
    if found is None:
        raise SystemExit("/accounts offers no provider")
    offered = re.findall(r'<option value="([^"]*)"', found[1])
    return [name for name in offered if name not in _SIMULATED]


def _households(client: httpx.Client) -> list[str]:
    return _ids(client, r'action="/households/([^/"]+)/delete"')


def _add_household(client: httpx.Client, name: str) -> str:
    before = _households(client)
    _submit(client, "/households", "/accounts", name=name)
    [new] = [found for found in _households(client) if found not in before]
    return new


def _add_account(client: httpx.Client, connector: str, household: str, label: str) -> str:
    """The number of the new account."""
    fields = {"connector": connector, "household": household, "label": label}
    page = _submit(client, "/accounts", "/accounts", **fields).headers["location"]
    account = page.split("/")[2]
    _must(account in _ids(client, r'href="/accounts/([^/"]+)/delete"'), "add an account")
    return account


def _step(client: httpx.Client, page: str) -> str:
    found = re.search(r'name="step" value="([^"]+)"', client.get(page).text)
    if found is None:
        raise SystemExit("the sign-in form has no step")
    return found[1]


def _sign_in(client: httpx.Client, account: str) -> str:
    """Give the invented credentials; returns where that leads."""
    page = f"/accounts/{account}/signin"
    secret = {"field_username": "somebody", "field_password": "invented"}
    fields = {"step": _step(client, page), "field_scenario": "multi_address", **secret}
    return _submit(client, page, page, **fields).headers["location"]


def _wait_for_bills(client: httpx.Client) -> tuple[list[str], list[str]]:
    """The locations and the unpaid bills of the first check."""
    for _ in range(100):
        locations = _ids(client, r'action="/accounts/[^/"]+/locations/([^/"]+)"')
        bills = _ids(client, r'action="/bills/([^/"]+)/paid"', "/")
        if locations and bills:
            return locations, bills
        time.sleep(0.2)
    raise SystemExit("the first check brought no bills")


def _bill_form(client: httpx.Client, bill: str) -> dict[str, str]:
    """The hidden fields of the form that marks a bill as paid, or takes that back."""
    today = _now().date()
    first = today.year * 12 + today.month - 1
    # A bill that is marked is only on the page of its month.
    months = [f"{number // 12}-{number % 12 + 1:02}" for number in range(first - 3, first + 4)]
    for path in ("/", *(f"/bills?month={month}" for month in months)):
        _, found, rest = client.get(path).text.partition(f'action="/bills/{bill}/paid"')
        if found:
            hidden = r'name="(paid|shown|next)" value="([^"]*)"'
            return dict(re.findall(hidden, rest.partition("</form>")[0]))
    raise SystemExit("this change did not work: find the form of a bill")


def _prove_bills(client: httpx.Client, account: str, household: str) -> None:
    """Move an address to the other household, and mark a bill as paid and back."""
    [location, *_], [bill, *_] = _wait_for_bills(client)
    path = f"/accounts/{account}/locations/{location}"
    _submit(client, path, "/accounts", household=household)
    form = client.get("/accounts").text.partition(f'action="{path}"')[2].partition("</form>")[0]
    _must(f'value="{household}" selected' in form, "move an address")
    form_before = _bill_form(client, bill)
    _submit(client, f"/bills/{bill}/paid", "/accounts", **form_before)
    marked = _bill_form(client, bill)
    _must((form_before["paid"], marked["paid"]) == ("1", "0"), "mark a bill as paid")
    _submit(client, f"/bills/{bill}/paid", "/accounts", **marked)
    _must(_bill_form(client, bill)["paid"] == "1", "take back the mark on a bill")


def _prove_code(client: httpx.Client, household: str) -> str:
    """Sign in with a code from a text message, after giving up once; returns the account."""
    account = _add_account(client, "simulated_sms", household, "Proof SMS")
    page = f"/accounts/{account}/signin"
    _sign_in(client, account)
    _must('name="reply"' in client.get(page).text, "ask for a code")
    _submit(client, f"{page}/restart", page)
    _must('name="field_username"' in client.get(page).text, "give up a sign-in")
    moved = _sign_in(client, account)
    # The first question may be which telephone to use.
    for reply in ("0", "123456"):
        fields = {"step": _step(client, page), "reply": reply}
        moved = _submit(client, f"{page}/answer", page, **fields).headers["location"]
    _must(moved.startswith("/?notice=signed_in"), "sign in with a code")
    return account


def _delete_account(client: httpx.Client, account: str, label: str) -> None:
    path = f"/accounts/{account}/delete"
    for _ in range(100):
        moved = _submit(client, path, path, label=label).headers["location"]
        # A check that is running has to end first.
        if not moved.endswith("account_busy"):
            break
        time.sleep(0.2)
    _must(client.get(path).status_code == 404, "delete an account")


def _delete_household(client: httpx.Client, household: str) -> None:
    _submit(client, f"/households/{household}/delete", "/accounts")
    _must(household not in _households(client), "delete a household")


def _require_only_simulated(client: httpx.Client) -> None:
    """Stop before anything is scanned if the attacks could reach a real provider."""
    # The form for a new account is only there once there is a household.
    household = _add_household(client, "Offer")
    if real := not_simulated(client.get("/accounts").text):
        raise SystemExit(f"the application offers real providers: {', '.join(real)}")
    _delete_household(client, household)


def _prove(client: httpx.Client, old: str, new: str) -> list[tuple[str, str]]:
    """Make every change once, look at its effect, and leave nothing behind but the password."""
    home, other = _add_household(client, "Proof"), _add_household(client, "Proof 2")
    account = _add_account(client, "simulated", home, "Proof")
    _must(_sign_in(client, account).startswith("/?notice=signed_in"), "sign in at a provider")
    _prove_bills(client, account, other)
    with_code = _prove_code(client, home)
    _delete_account(client, account, "Proof")
    _delete_account(client, with_code, "Proof SMS")
    _delete_household(client, home)
    _delete_household(client, other)
    fields = {"current_password": old, "password": new, "password_repeat": new}
    _submit(client, "/settings", "/settings", **fields)
    _must(client.get("/accounts").status_code == 303, "end the sessions with a new password")
    _submit(client, "/signin", "/signin", password=new)
    _must(client.get("/accounts").status_code == 200, "sign in with the new password")
    paths = (
        "/households",
        "/households/{household_id}/delete",
        "/accounts",
        "/accounts/{account_id}/delete",
        "/accounts/{account_id}/locations/{location_id}",
        "/accounts/{account_id}/signin",
        "/accounts/{account_id}/signin/answer",
        "/accounts/{account_id}/signin/restart",
        "/bills/{bill_id}/paid",
        "/settings",
    )
    return [("POST", path) for path in paths]


def make_stoppable(repo: Repo, account: str, now: datetime) -> dict[str, list[str]]:
    """Report, as a provider could, one address no longer and no balance for the other.

    Both can then be stopped counting. The account was checked with the two invented addresses.
    """
    places = {item.provider_location_id: item for item in repo.list_locations(account)}
    cabin, home = places["SIM-CABIN"], places["SIM-HOME"]
    run = repo.start_run(account, now)
    repo.save_locations(account, [LocationFacts("SIM-CABIN", cabin.label, ())], now)
    repo.finish_run(run, RunOutcome.OK, None, 0, now)
    return {"stop_account_id": [account], "stop_location_id": [cabin.id, home.id]}


def _stoppable(client: httpx.Client, household: str) -> dict[str, list[str]]:
    """An account of its own, so that the other pages keep what they need."""
    account = _add_account(client, "simulated", household, "Stop")
    _sign_in(client, account)
    engine = open_database(Settings().data_dir)
    try:
        repo = Repo(engine)
        for _ in range(100):
            # The first check has to end, or it would report everything again.
            runs = repo.list_runs(account, 1)
            if runs and runs[0].outcome is RunOutcome.OK:
                break
            time.sleep(0.2)
        else:
            raise SystemExit("this change did not work: the check of the account to stop")
        ids = make_stoppable(repo, account, _now())
    finally:
        engine.dispose()
    cabin, home = ids["stop_location_id"]
    for location, what in ((cabin, "balance"), (home, "location")):
        page = client.get(f"/accounts/{account}/locations/{location}/stop/{what}")
        _must(page.status_code == 200, f"offer to stop counting the {what}")
    return ids


def _fill(client: httpx.Client) -> dict[str, list[str]]:
    """Two households, an account with bills, one that waits for a code, and some to delete."""
    households = [_add_household(client, name) for name in ("Home", "Cabin")]
    accounts = [
        _add_account(client, connector, households[0], connector)
        for connector in ("simulated", "simulated_sms")
    ]
    for account in accounts:
        _sign_in(client, account)
    locations, bills = _wait_for_bills(client)
    return {
        "household_id": households,
        "account_id": accounts,
        "location_id": locations,
        "bill_id": bills,
        "spare_household": [_add_household(client, "Spare")],
        "spare_account": [_add_account(client, "simulated", households[0], _SPARE)],
        **_stoppable(client, households[0]),
    }


def _offer(parameter: dict[str, Any], known: list[str] | None) -> None:
    if known:
        parameter["schema"] = {"anyOf": [{"enum": known}, {"type": "string"}]}
        parameter["example"] = known[0]


def _description(ids: dict[str, list[str]], tokens: dict[str, str]) -> dict[str, Any]:
    """The OpenAPI file, with values that lead past the first checks of a page."""
    folder = Path(tempfile.mkdtemp())
    engine = open_database(folder)
    repo, registry = Repo(engine), Registry(enable_simulated=True, providers=())
    vault = Vault(repo, generate_key(), _now)
    runner = Runner(repo, vault, registry, _now, Attempts(_now, repo))
    settings = Settings()
    window = (settings.window_start, settings.window_end)
    scheduler = Scheduler(runner, repo, registry, _now, window=window)
    services = Services(repo, vault, registry, runner, scheduler, _now)
    found = create_app(settings, services, describe=True).openapi()
    engine.dispose()
    # It would end the session of the scan.
    del found["paths"]["/signout"]
    schemas = found["components"]["schemas"]
    for path, operations in found["paths"].items():
        for method, operation in operations.items():
            for parameter in operation.get("parameters", []):
                name = parameter["name"]
                if "/stop/" in path:
                    # Only what the provider has dropped leads past the first checks.
                    known_here = {**ids, "what": ["balance", "location"]}
                    known_here |= {key: ids[f"stop_{key}"] for key in ("account_id", "location_id")}
                    _offer(parameter, known_here.get(name))
                    continue
                if method == "post" and path.endswith("/delete"):
                    # What the other operations need has to stay.
                    name = "spare_" + name.removesuffix("_id")
                _offer(parameter, ids.get(name))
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
    if "name" in fields:
        fields["name"] = {"anyOf": [{"enum": ["Example"]}, {"type": "string"}]}
    if "label" in fields:
        fields["label"] = {"anyOf": [{"enum": [_SPARE]}, {"type": "string"}]}
    if "connector" in fields:
        fields["connector"] = {"enum": ["simulated", "simulated_sms", "other"]}
    if not name:
        # These read the form themselves, so the application cannot describe them.
        for field in ("step", "reply", "field_username", "field_password", "field_scenario"):
            fields[field] = {"type": "string"}
    holder["schema"] = schema


def before(setup_token: str) -> dict[str, Any]:
    """Choose a password, sign in, add data; returns what the scanners need."""
    chosen, final = "an invented password", "another invented password"
    with _client() as client:
        secret = {"setup_token": setup_token, "password": chosen, "password_repeat": chosen}
        _submit(client, "/setup", "/setup", **secret)
        _submit(client, "/signin", "/signin", password=chosen)
        _require_only_simulated(client)
        proven = _prove(client, chosen, final)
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
    return {"cookie": cookie, "openapi": _description(ids, tokens), "proven": proven}


def after() -> dict[str, Any]:
    """Whether the session of the scan is still good, and what the scan has left behind."""
    with _client(_KEPT.read_text()) as client:
        page = client.get("/accounts", timeout=60)
        households = set(re.findall(r'action="/households/([^/"]+)/delete"', page.text))
        if households:
            # The session can still change something.
            _delete_household(client, _add_household(client, "After"))
    return {"signed_in": 'action="/signout"' in page.text, "households": len(households)}


if __name__ == "__main__":
    print(json.dumps(after() if sys.argv[1] == "after" else before(sys.argv[1])))
