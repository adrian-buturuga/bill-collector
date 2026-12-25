"""The reader of web pages, also against pages made to cost time or memory."""

import subprocess
import sys

import pytest

from bill_collector.connectors import pages
from bill_collector.connectors.pages import Element, PageError, parse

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
