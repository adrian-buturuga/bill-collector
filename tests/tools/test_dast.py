"""What counts as a scan of the application, and what stops it."""

from typing import Any

import pytest

import judge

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


def test_the_attacks_are_counted() -> None:
    line = "INFO HostProcess - completed host/plugin http://target:8080 | {} in 1.2s with {} "
    log = "\n".join(line.format(*rule) + "message(s) sent" for rule in [("Xss", 616), ("Sql", 40)])
    assert judge.attacks(log) == (2, 656)
    assert judge.attacks("") == (0, 0)


def test_errors_of_the_application_are_found() -> None:
    broken = exchange("GET", "/bills", 500)
    assert judge.server_errors(har(*GOOD, broken)) == ["GET /bills: 500"]
    assert judge.server_errors(har(*GOOD)) == []
    log = "2026 INFO x ok\n2026 ERROR bill_collector.web.shield request failed [KeyError]"
    assert len(judge.log_problems(log)) == 1


@pytest.mark.parametrize(("code", "high"), [("3", 1), ("2", 0), ("0", 0)])
def test_only_high_risks_fail(code: str, high: int) -> None:
    found = {
        "riskcode": code,
        "confidence": "2",
        "riskdesc": "High (Medium)",
        "alert": "SQL Injection",
        "count": "1",
        "instances": [{"method": "GET", "uri": "http://target:8080/"}],
    }
    report = {"site": [{"@name": "http://target:8080", "alerts": [found]}]}
    assert [len(part) for part in judge.alerts(report)] == [high, 1 - high]
    assert judge.scanned_sites(report) == ["http://target:8080"]


def test_only_an_alert_that_the_plan_calls_false_is_left_out() -> None:
    def alert(confidence: str) -> dict[str, Any]:
        named = {"riskcode": "3", "riskdesc": "High", "alert": f"confidence {confidence}"}
        return named | {"confidence": confidence, "count": "0", "instances": []}

    report = {"site": [{"@name": "x", "alerts": [alert("0"), alert("1")]}]}
    high, other = judge.alerts(report)
    assert len(high) == 1
    assert "confidence 1" in high[0]
    assert other == []
