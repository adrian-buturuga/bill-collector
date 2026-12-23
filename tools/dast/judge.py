"""Decides whether a scan passed. A scan that only saw the sign-in page has not.

The records of both scanners are HAR files, with every request and its answer.
"""

import re
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import urlsplit

# Only pages for somebody who is signed in have this button.
_SIGNED_IN = 'action="/signout"'
_REFUSED = frozenset({0, 400, 401, 403, 413, 415, 429})
# ZAP's codes; 3 is "high".
_HIGH = 3
_FALSE_ALARM = "0"


def alerts(report: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The findings of ZAP: those of high risk, which fail the scan, and the others."""
    high: list[str] = []
    other: list[str] = []
    for site in report["site"]:
        for alert in site["alerts"]:
            # Marked as a false alarm by the plan. ZAP lists it nevertheless, without a place.
            if alert["confidence"] == _FALSE_ALARM:
                continue
            places = [f"{item['method']} {item['uri']}" for item in alert["instances"][:3]]
            text = f"{alert['riskdesc']}: {alert['alert']} ({alert['count']}): {', '.join(places)}"
            (high if int(alert["riskcode"]) >= _HIGH else other).append(text)
    return high, other


def scanned_sites(report: dict[str, Any]) -> list[str]:
    """The addresses the report of ZAP is about."""
    return [site["@name"] for site in report["site"]]


def attacks(log: str) -> tuple[int, int]:
    """How many rules of the active scan of ZAP ran, and how many requests they sent."""
    sent = re.findall(r"completed host/plugin .* with (\d+) message\(s\) sent", log)
    return len(sent), sum(map(int, sent))


def _entries(har: dict[str, Any]) -> Iterator[tuple[str, str, int, str, str]]:
    """Method, path, status, address of a redirect and text of each exchange."""
    for entry in har["log"]["entries"]:
        request, response = entry["request"], entry["response"]
        moved = [h["value"] for h in response["headers"] if h["name"].lower() == "location"]
        path = urlsplit(request["url"]).path or "/"
        text = response["content"].get("text") or ""
        yield request["method"], path, response["status"], "".join(moved), text


def _pattern(template: str) -> re.Pattern[str]:
    return re.compile(re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(template)))


def _got_through(method: str, status: int, moved: str, text: str) -> bool:
    """Whether the application did what was asked, for somebody who is signed in."""
    if method == "GET":
        return status == 200 and _SIGNED_IN in text
    # Every change ends with a redirect; without a session that leads to the sign-in page. A form
    # that is shown again says that the page itself looked at what was sent.
    if status == 303:
        return not moved.startswith(("/signin", "/setup"))
    return status not in _REFUSED and status < 500 and _SIGNED_IN in text


def not_reached(har: dict[str, Any], wanted: Iterable[tuple[str, str]]) -> list[str]:
    """The operations, as method and path of the description, that no request got through to."""
    left = {(method, path): _pattern(path) for method, path in wanted}
    for method, path, status, moved, text in _entries(har):
        if _got_through(method, status, moved, text):
            for found in [k for k, p in left.items() if k[0] == method and p.fullmatch(path)]:
                del left[found]
    return sorted(f"{method} {path}" for method, path in left)


def server_errors(har: dict[str, Any]) -> list[str]:
    """Requests that the application failed at."""
    found = {f"{m} {path}: {status}" for m, path, status, _, _ in _entries(har) if status >= 500}
    return sorted(found)


def log_problems(log: str) -> list[str]:
    """What the application itself reports as an error."""
    return [line for line in log.splitlines() if re.search(r"\b(ERROR|CRITICAL|Traceback)\b", line)]
