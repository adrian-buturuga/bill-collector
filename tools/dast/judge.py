"""Decides whether a scan passed. A scan that only saw the sign-in page has not.

The records of both scanners are HAR files, with every request and its answer.
"""

import re
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit

# Only pages for somebody who is signed in have this button.
_SIGNED_IN = 'action="/signout"'
_REFUSED = frozenset({0, 400, 401, 403, 404, 413, 415, 429})
# ZAP's codes.
_HIGH, _MEDIUM = 3, 2
_FALSE_ALARM = "0"

# Where each change leads once it has really been made. A refusal is a redirect as well, but to
# another place or with another notice.
_DONE = {
    "/households": r"/accounts\?notice=household_added",
    "/households/{household_id}/delete": r"/accounts\?notice=household_deleted",
    "/accounts": r"/accounts/[^/]+/signin",
    "/accounts/{account_id}/delete": r"/accounts\?notice=account_deleted",
    "/accounts/{account_id}/locations/{location_id}": r"/accounts\?notice=location_moved",
    "/accounts/{account_id}/check": r".*[?&]notice=check_started",
    "/accounts/{account_id}/signin": r"/\?notice=signed_in.*",
    "/accounts/{account_id}/signin/answer": r"/\?notice=signed_in.*",
    "/bills/{bill_id}/paid": r".*[?&]notice=paid_(set|cleared)",
    "/settings": r"/signin",
}
# These must be shown to work, or the scan may have been knocking on a wall.
MAIN_CHANGES = (
    ("POST", "/households"),
    ("POST", "/households/{household_id}/delete"),
    ("POST", "/accounts"),
    ("POST", "/accounts/{account_id}/delete"),
    ("POST", "/accounts/{account_id}/locations/{location_id}"),
    ("POST", "/bills/{bill_id}/paid"),
    ("POST", "/settings"),
)


def alerts(report: dict[str, Any], excused: Collection[str]) -> tuple[list[str], list[str]]:
    """The findings of ZAP: those that fail the scan, and the others.

    High and medium risks fail it. ``excused`` holds the medium ones with a written exception.
    """
    blocking: list[str] = []
    other: list[str] = []
    for site in report["site"]:
        for alert in site["alerts"]:
            # Marked as a false alarm by the plan. ZAP lists it nevertheless, without a place.
            if alert["confidence"] == _FALSE_ALARM:
                continue
            places = [f"{item['method']} {item['uri']}" for item in alert["instances"][:3]]
            text = f"{alert['riskdesc']}: {alert['alert']} ({alert['count']}): {', '.join(places)}"
            risk, is_excused = int(alert["riskcode"]), f"ZAP-{alert['pluginid']}" in excused
            is_blocking = risk >= _HIGH or (risk == _MEDIUM and not is_excused)
            (blocking if is_blocking else other).append(text)
    return blocking, other


def scanned_sites(report: dict[str, Any]) -> list[str]:
    """The addresses the report of ZAP is about."""
    return [site["@name"] for site in report["site"]]


def attacks(log: str) -> tuple[int, int]:
    """How many rules of the active scan of ZAP sent anything, and how many requests."""
    found = re.findall(r"completed host/plugin .* with (\d+) message\(s\) sent", log)
    sent = [int(number) for number in found if int(number) > 0]
    return len(sent), sum(sent)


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
    """Whether the page itself dealt with the request, for somebody who is signed in.

    That includes a refusal of what was sent, but not an address that does not exist.
    """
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


def only_refused(har: dict[str, Any], wanted: Iterable[tuple[str, str]]) -> list[str]:
    """The changes that the scanner tried but never brought about."""
    left = {path for method, path in wanted if method == "POST"}
    for method, path, status, moved, _ in _entries(har):
        if method == "POST" and status == 303:
            for template in [t for t in left if _pattern(t).fullmatch(path)]:
                if template in _DONE and re.fullmatch(_DONE[template], moved):
                    left.remove(template)
    return sorted(f"POST {path}" for path in left)


def not_shown(har: dict[str, Any], proven: Iterable[Sequence[str]]) -> list[str]:
    """The main changes that neither the scanner nor the preparation has really made."""
    known = {" ".join(change) for change in proven}
    return [change for change in only_refused(har, MAIN_CHANGES) if change not in known]


def server_errors(har: dict[str, Any]) -> list[str]:
    """Requests that the application failed at."""
    found = {f"{m} {path}: {status}" for m, path, status, _, _ in _entries(har) if status >= 500}
    return sorted(found)


def log_problems(log: str) -> list[str]:
    """What the application itself reports as an error."""
    return [line for line in log.splitlines() if re.search(r"\b(ERROR|CRITICAL|Traceback)\b", line)]
