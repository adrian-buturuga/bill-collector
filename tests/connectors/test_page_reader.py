"""The reader of web pages, also against pages made to cost time or memory."""

import asyncio
import json
import subprocess
import sys
import time

import httpx
import pytest

from bill_collector.connectors import pages
from bill_collector.connectors.http import restricted_client
from bill_collector.connectors.pages import Element, PageError, cookies, parse, restore

PAGE = """<!DOCTYPE html>
<html><head><script id="cfg">[{"id": "1&amp;"}]</script></head>
<body>
  <div class="row first" data-address="a">one <span>two</span> three<br/>four</div>
  <div class="row"><input type="radio" value="7" checked></div>
</body></html>"""


def test_elements_attributes_and_text() -> None:
    root = parse(PAGE)
    first, second = root.find_all("div", "row")
    assert first.attributes == {"class": "row first", "data-address": "a"}
    assert first.text == "one "
    assert [(child.tag, child.text, child.tail) for child in first.children] == [
        ("span", "two", " three"),
        ("br", "", "four"),
    ]
    assert second.children[0].attributes["checked"] == ""
    # A script is text, not markup, and is left as it is.
    assert root.find_all("script", id="cfg")[0].text == '[{"id": "1&amp;"}]'


def test_find_all_by_tag_class_and_attribute() -> None:
    root = parse(PAGE)
    assert [e.tag for e in root.find_all(cls="first")] == ["div"]
    assert [e.tag for e in root.find_all(**{"data-address": "a"})] == ["div"]
    assert [e.attributes["value"] for e in root.find_all("input", type="radio")] == ["7"]
    assert root.find_all("div", "row", **{"data-address": "b"}) == []
    assert root.find_all("ro") == []


def test_document_order_of_the_text() -> None:
    root = parse("<p><b>Total</b> 10 <i>LEI</i></p>after")
    assert [text.strip() for text in root.texts()] == ["Total", "10", "LEI", "after"]
    assert isinstance(root, Element)


def test_character_references_are_decoded() -> None:
    (cell,) = parse('<td title="a&amp;b">1&period;5 &icirc;n</td>').find_all("td")
    assert (cell.attributes["title"], cell.text) == ("a&b", "1.5 în")


def test_unclosed_items_are_siblings_and_stray_ends_are_ignored() -> None:
    root = parse("<ul></div>" + "<li>x" * 500 + "</ul>" + "<p>y" * 500)
    assert len(root.find_all("li")) == 500
    assert len(root.find_all("ul")[0].children) == 500
    assert len(root.find_all("p")) == 500


def test_an_end_tag_closes_what_was_left_open_inside() -> None:
    root = parse("<div><span><b>x</div>y")
    (div,) = root.find_all("div")
    assert div.tail == "y"


def test_too_deep_is_refused() -> None:
    assert parse("<div>" * pages.MAX_DEPTH)
    with pytest.raises(PageError):
        parse("<div>" * (pages.MAX_DEPTH + 1))


def test_too_many_elements_are_refused() -> None:
    assert parse("<br>" * pages.MAX_ELEMENTS)
    with pytest.raises(PageError):
        parse("<br>" * (pages.MAX_ELEMENTS + 1))


def test_a_full_page_with_text_between_all_its_elements_is_read() -> None:
    root = parse("<br>x" * pages.MAX_ELEMENTS)
    assert len(root.find_all("br")) == pages.MAX_ELEMENTS
    assert sum(1 for _ in root.texts()) == pages.MAX_ELEMENTS


def test_too_many_pieces_of_text_are_refused() -> None:
    assert parse("<" * pages.MAX_TEXTS).text == "<" * pages.MAX_TEXTS
    with pytest.raises(PageError):
        parse("<" * (pages.MAX_TEXTS + 1))


@pytest.mark.parametrize(
    "unit",
    [
        "<", "</", "<!", "<?", "<![", "<![CDATA[", "<!--", "<!x", "&", "&#", "&#x", "<a", "<a ",
        "<a b=", '<a b="', "<a '", "</a", "</x>", "<!---->", "<br>", "<script>", "a<", "< a ",
        "<a/", "x",
    ],
)  # fmt: skip
def test_a_hostile_page_of_five_megabytes_is_quick(unit: str) -> None:
    script = (
        "import sys, time\n"
        "from bill_collector.connectors.pages import PageError, parse\n"
        "unit = sys.argv[1]\n"
        "started = time.process_time()\n"
        "try:\n"
        "    parse(unit * (5 * 1024 * 1024 // len(unit)))\n"
        "except PageError:\n"
        "    pass\n"
        "assert time.process_time() - started < 5\n"
    )
    # In its own process: a parser that goes quadratic cannot be interrupted from here.
    # The limit is on processor time, so that a busy computer does not fail the test.
    subprocess.run([sys.executable, "-c", script, unit], check=True, timeout=60)


# Cookies that are stored with a session

HOSTS = frozenset({"www.digi.ro", "auth.digi.ro"})
AHEAD = 4_000_000_000


def client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        set_cookies = [
            ("set-cookie", "own=1; Path=/account; Secure"),
            ("set-cookie", "wide=2; Domain=digi.ro; Path=/; Expires=Thu, 01 Jan 2099 00:00:00 GMT"),
        ]
        first = request.url.path == "/start"
        return httpx.Response(200, headers=set_cookies if first else [])

    return restricted_client(HOSTS, transport=httpx.MockTransport(handler))


def sent(http: httpx.AsyncClient, url: str) -> str:
    async def run() -> str:
        return str((await http.get(url)).request.headers.get("cookie", ""))

    return asyncio.run(run())


def test_cookies_keep_their_meaning_through_a_stored_session() -> None:
    first = client()
    sent(first, "https://www.digi.ro/start")
    stored = json.loads(json.dumps(cookies(first)))
    assert sorted(stored, key=lambda cookie: cookie["name"]) == [
        {"name": "own", "value": "1", "domain": "www.digi.ro", "path": "/account", "expiry": None},
        {
            "name": "wide",
            "value": "2",
            "domain": ".digi.ro",
            "path": "/",
            "expiry": 4_070_908_800,
        },
    ]
    second = client()
    restore(second, stored, HOSTS)
    assert cookies(second) == cookies(first)
    for url in ("https://www.digi.ro/account/x", "https://auth.digi.ro/account/x"):
        assert sent(second, url) == sent(first, url), url
    assert sent(second, "https://www.digi.ro/other") == "wide=2"
    specified = {c.name: c.domain_specified for c in second.cookies.jar}
    assert specified == {"own": False, "wide": True}


def stored_cookie(domain: str, expiry: int | None = None) -> dict[str, object]:
    return {"name": "n", "value": "v", "domain": domain, "path": "/", "expiry": expiry}


@pytest.mark.parametrize(
    "domain",
    ["www.digi.ro", "WWW.DIGI.RO", ".www.digi.ro", ".digi.ro", "auth.digi.ro"],
)
def test_a_cookie_of_the_hosts_is_restored(domain: str) -> None:
    http = client()
    restore(http, [stored_cookie(domain, AHEAD)], HOSTS)
    # The jar writes every domain in small letters.
    assert [c["domain"] for c in cookies(http)] == [domain.lower()]


@pytest.mark.parametrize(
    "domain",
    [
        "evil.test",
        ".evil.test",
        "digi.ro",
        "other.digi.ro",
        ".other.digi.ro",
        ".www.digi.ro.evil.test",
        "ww.digi.ro",
        ".igi.ro",
        ".ro",
        "",
    ],
)
def test_a_cookie_of_another_host_is_dropped(domain: str) -> None:
    http = client()
    restore(http, [stored_cookie(domain)], HOSTS)
    assert cookies(http) == []


def test_an_expired_cookie_is_dropped() -> None:
    http = client()
    past = int(time.time()) - 1
    restore(http, [stored_cookie("www.digi.ro", past), stored_cookie("www.digi.ro", 0)], HOSTS)
    assert cookies(http) == []


def test_restored_cookies_are_not_sent_without_encryption() -> None:
    http = client()
    restore(http, [stored_cookie("www.digi.ro")], HOSTS)
    assert all(cookie.secure for cookie in http.cookies.jar)


GOOD = stored_cookie("www.digi.ro")
DAMAGED: list[object] = [
    None,
    "sid=1",
    ["n", "v"],
    {},
    *({k: v for k, v in GOOD.items() if k != missing} for missing in GOOD),
    GOOD | {"name": None},
    GOOD | {"name": 1},
    GOOD | {"value": 5},
    GOOD | {"domain": None},
    GOOD | {"path": 3},
    GOOD | {"expiry": "4000000000"},
    GOOD | {"expiry": True},
]


@pytest.mark.parametrize("entry", DAMAGED)
def test_a_damaged_entry_is_skipped(entry: object) -> None:
    http = client()
    restore(http, [entry, GOOD | {"name": "kept"}], HOSTS)  # type: ignore[list-item]
    assert [c["name"] for c in cookies(http)] == ["kept"]


def test_a_cookie_may_be_without_a_value() -> None:
    http = client()
    restore(http, [GOOD | {"value": None}], HOSTS)
    assert [c["value"] for c in cookies(http)] == [None]


@pytest.mark.parametrize("page", ["<p>&#{};</p>", '<p title="&#{};">x</p>'])
def test_a_number_too_long_to_read(page: str) -> None:
    # Python refuses to turn this many digits into a number.
    with pytest.raises(PageError):
        parse(page.format("1" * 5000))
