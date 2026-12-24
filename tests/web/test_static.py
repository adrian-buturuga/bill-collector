import json
import re
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pytest
from website import Site, open_site

import bill_collector.web

WEB = Path(bill_collector.web.__file__).parent
STATIC = WEB / "static"


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    with open_site(tmp_path) as site:
        yield site


def test_htmx_is_the_recorded_release() -> None:
    record = json.loads((STATIC / "htmx.json").read_text("utf-8"))
    content = (STATIC / "htmx.min.js").read_bytes()
    assert sha256(content).hexdigest() == record["sha256"]
    assert f'version:"{record["version"]}"'.encode() in content
    assert record["licence"] == "0BSD"
    notices = (Path(__file__).parents[2] / "THIRD_PARTY_NOTICES.md").read_text("utf-8")
    assert record["sha256"] in notices and f"htmx {record['version']}" in notices


def test_htmx_runs_without_what_the_policy_forbids(site: Site) -> None:
    browser = site.browser()
    browser.sign_in()
    page = browser.get("/").text
    found = re.search(r"<meta name=\"htmx-config\" content='([^']+)'>", page)
    assert found is not None
    config = json.loads(found[1])
    assert config["allowEval"] is False
    assert config["includeIndicatorStyles"] is False
    assert config["allowScriptTags"] is False
    assert config["selfRequestsOnly"] is True
    # Pages show bills, so none is kept in the browser's storage.
    assert config["historyCacheSize"] == 0
    # Error pages are shown too.
    swaps = {rule["code"]: rule["swap"] for rule in config["responseHandling"]}
    assert swaps == {"204": False, "[23]..": True, "[45]..": True}
    assert '<script src="/static/htmx.min.js" defer></script>' in page
    assert "<script" not in site.browser().get("/signin").text


def test_the_style_sheet_loads_nothing() -> None:
    css = (STATIC / "app.css").read_text("utf-8")
    assert not re.search(r"@import|url\(|https?:", css)


def test_every_page_has_an_icon(site: Site) -> None:
    visitor = site.browser()
    found = re.search(r'<link rel="icon" href="([^"]+)"', visitor.get("/signin").text)
    assert found is not None
    icon = visitor.get(found[1])
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/svg+xml"
    assert not re.search(r"<script|<style|href=|https?:(?!//www\.w3\.org/2000/svg)", icon.text)
