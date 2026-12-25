"""What counts as a scan of the application, and what stops it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import judge
import prepare
from bill_collector.domain.bills import LocationFacts
from bill_collector.domain.money import Money
from bill_collector.overview import build_overview, dismissible
from bill_collector.storage.repo import AccountState, Repo, open_database

PAGE = '<form method="post" action="/signout">'
WANTED = [("GET", "/accounts"), ("GET", "/accounts/{account_id}/signin"), ("POST", "/households")]


def exchange(
    method: str, path: str, status: int, text: str = "", moved: str | None = None
) -> dict[str, Any]:
    headers = [] if moved is None else [{"name": "location", "value": moved}]
    content = {"text": text}
    return {
        "request": {"method": method, "url": f"http://target:8080{path}"},
        "response": {"status": status, "headers": headers, "content": content},
    }


def har(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"log": {"entries": list(entries)}}


GOOD = [
    exchange("GET", "/accounts?lang=ro", 200, PAGE),
    exchange("GET", "/accounts/abc/signin", 200, PAGE),
    exchange("POST", "/households", 303, moved="/accounts?notice=household_added"),
]


def test_a_scan_that_got_everywhere_counts() -> None:
    assert judge.not_reached(har(*GOOD), WANTED) == []


def test_a_scan_that_only_saw_the_sign_in_page_does_not() -> None:
    seen = har(
        exchange("GET", "/accounts", 303, moved="/signin?next=%2Faccounts"),
        exchange("GET", "/accounts/abc/signin", 303, moved="/signin"),
        exchange("GET", "/signin", 200, "<form>"),
        exchange("POST", "/households", 401, PAGE),
        exchange("POST", "/households", 403, PAGE),
        exchange("POST", "/households", 303, moved="/signin"),
    )
    assert len(judge.not_reached(seen, WANTED)) == 3
    assert len(judge.not_reached(har(), WANTED)) == 3


@pytest.mark.parametrize(
    "entry",
    [
        exchange("GET", "/accounts", 200, "a page without a session"),
        exchange("GET", "/accounts", 404, PAGE),
        exchange("POST", "/accounts", 303, moved="/accounts"),
        exchange("GET", "/accounts/abc", 200, PAGE),
    ],
    ids=["signed out", "not found", "other method", "other page"],
)
def test_what_does_not_count_as_reaching_a_page(entry: dict[str, Any]) -> None:
    assert judge.not_reached(har(entry, *GOOD[1:]), WANTED) == ["GET /accounts"]


def test_a_page_that_was_not_found_was_not_reached() -> None:
    wanted = [("POST", "/bills/{bill_id}/paid"), ("POST", "/accounts/{account_id}/delete")]
    seen = har(
        exchange("POST", "/bills/zzz/paid", 404, PAGE),
        exchange("POST", "/accounts/zzz/delete", 404, PAGE),
    )
    assert len(judge.not_reached(seen, wanted)) == 2


@pytest.mark.parametrize(
    ("path", "status", "moved", "done"),
    [
        ("/households", 303, "/accounts?notice=household_added", True),
        ("/households", 303, "/accounts?notice=name_invalid", False),
        ("/accounts", 303, "/accounts/abc/signin", True),
        ("/accounts", 303, "/accounts?notice=name_invalid", False),
        ("/accounts/abc/delete", 303, "/accounts?notice=account_deleted", True),
        ("/accounts/abc/delete", 422, None, False),
        ("/accounts/abc/check", 303, "/?notice=check_too_soon", False),
        ("/accounts/abc/signin", 303, "/accounts/abc/signin", False),
        ("/accounts/abc/signin", 303, "/?notice=signed_in", True),
        ("/bills/abc/paid", 303, "/bills?notice=paid_changed", False),
        ("/bills/abc/paid", 303, "/bills?month=2026-01&notice=paid_set", True),
        ("/settings", 303, "/signin", True),
        ("/settings", 422, None, False),
    ],
)
def test_a_refusal_is_not_a_success(path: str, status: int, moved: str | None, done: bool) -> None:
    pattern = path.replace("bills/abc", "bills/{bill_id}").replace("abc", "{account_id}")
    seen = har(exchange("POST", path, status, PAGE, moved=moved))
    assert judge.only_refused(seen, [("POST", pattern)]) == ([] if done else [f"POST {pattern}"])


def test_the_main_changes_must_have_worked() -> None:
    every = [list(change) for change in judge.MAIN_CHANGES]
    assert judge.not_shown(har(), every) == []
    assert judge.not_shown(har(), every[1:]) == [" ".join(every[0])]
    added = exchange("POST", "/households", 303, moved="/accounts?notice=household_added")
    without = [change for change in every if change != ["POST", "/households"]]
    assert judge.not_shown(har(added), without) == []
    assert ("POST", "/settings") in judge.MAIN_CHANGES


def test_the_attacks_are_counted() -> None:
    rules = [("Xss", 616), ("Sql", 40), ("Heartbleed", 0)]
    line = "INFO HostProcess - completed host/plugin http://target:8080 | {} in 1.2s with {} "
    log = "\n".join(line.format(*rule) + "message(s) sent" for rule in rules)
    assert judge.attacks(log) == (2, 656)
    assert judge.attacks("") == (0, 0)


def test_errors_of_the_application_are_found() -> None:
    broken = exchange("GET", "/bills", 500)
    assert judge.server_errors(har(*GOOD, broken)) == ["GET /bills: 500"]
    assert judge.server_errors(har(*GOOD)) == []
    log = "2026 INFO x ok\n2026 ERROR bill_collector.web.shield request failed [KeyError]"
    assert len(judge.log_problems(log)) == 1


@pytest.mark.parametrize(
    ("code", "excepted", "blocking"),
    [("3", [], 1), ("2", [], 1), ("1", [], 0), ("0", [], 0)]
    # A medium one may wait for a while, with a written reason. A high one may not.
    + [("2", ["ZAP-40018"], 0), ("2", ["ZAP-4001"], 1), ("3", ["ZAP-40018"], 1)],
)
def test_high_and_medium_risks_fail(code: str, excepted: list[str], blocking: int) -> None:
    found = {
        "pluginid": "40018",
        "riskcode": code,
        "confidence": "2",
        "riskdesc": "High (Medium)",
        "alert": "SQL Injection",
        "count": "1",
        "instances": [{"method": "GET", "uri": "http://target:8080/"}],
    }
    report = {"site": [{"@name": "http://target:8080", "alerts": [found]}]}
    assert [len(part) for part in judge.alerts(report, excepted)] == [blocking, 1 - blocking]
    assert judge.scanned_sites(report) == ["http://target:8080"]


def test_only_an_alert_that_the_plan_calls_false_is_left_out() -> None:
    def alert(confidence: str) -> dict[str, Any]:
        named = {"riskcode": "3", "riskdesc": "High", "alert": f"confidence {confidence}"}
        named["pluginid"] = "1"
        return named | {"confidence": confidence, "count": "0", "instances": []}

    report = {"site": [{"@name": "x", "alerts": [alert("0"), alert("1")]}]}
    high, other = judge.alerts(report, [])
    assert len(high) == 1
    assert "confidence 1" in high[0]
    assert other == []


def test_the_scan_has_an_address_and_a_balance_to_stop_counting(tmp_path: Path) -> None:
    engine = open_database(tmp_path / "data")
    repo, now = Repo(engine), datetime.now(UTC)
    account = repo.add_account(repo.add_household("Home").id, "simulated", "Stop").id
    repo.set_state(account, AccountState.OK)
    reported = [
        LocationFacts("SIM-HOME", "1 Example Street", ()),
        LocationFacts("SIM-CABIN", "2 Imaginary Lane", (), Money(4300, "RON")),
    ]
    repo.save_locations(account, reported, now - timedelta(minutes=1))

    ids = prepare.make_stoppable(repo, account, now)

    (household,) = build_overview(repo, now).households
    views = {view.id: view for view in household.accounts[0].locations}
    cabin, home = ids["stop_location_id"]
    assert ids["stop_account_id"] == [account]
    assert dismissible(views[cabin], "balance")
    assert dismissible(views[home], "location")
    engine.dispose()


def test_the_stop_pages_are_described_with_what_can_be_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", str(tmp_path))
    others = ("household_id", "account_id", "location_id", "bill_id")
    ids = {name: ["other"] for name in (*others, "spare_household", "spare_account")}
    ids |= {"stop_account_id": ["a"], "stop_location_id": ["cabin", "home"]}
    tokens = {"": "t", "/signin": "t", "/setup": "t"}

    found = prepare._description(ids, tokens)

    operations = found["paths"]["/accounts/{account_id}/locations/{location_id}/stop/{what}"]
    for method in ("get", "post"):
        examples = {item["name"]: item["example"] for item in operations[method]["parameters"]}
        assert examples == {"account_id": "a", "location_id": "cabin", "what": "balance"}
    # Other pages keep their own.
    [location] = [
        item
        for item in found["paths"]["/accounts/{account_id}/locations/{location_id}"]["post"][
            "parameters"
        ]
        if item["name"] == "location_id"
    ]
    assert location["example"] == "other"
