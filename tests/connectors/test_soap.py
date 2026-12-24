import traceback
from typing import Any

import httpx
import pytest

from bill_collector.connectors.base import ConnectorError, ErrorCategory
from bill_collector.connectors.soap import is_fault, parse_soap

ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:x="http://www.w3.org/2001/XMLSchema-instance" xmlns:n="urn:example">'
    "<s:Header/><s:Body>{}</s:Body></s:Envelope>"
)


def parse(answer: str) -> tuple[str, Any]:
    return parse_soap(httpx.Response(200, content=ENVELOPE.format(answer).encode()))


def test_answer_name_and_content() -> None:
    name, content = parse(
        "<n:listResponse><Rows><id> A1 </id><total>10.50</total></Rows>"
        "<Rows><id>A2</id></Rows></n:listResponse>"
    )
    assert name == "listResponse"
    assert content == {"Rows": [{"id": "A1", "total": "10.50"}, {"id": "A2"}]}


def test_one_element_is_not_a_list() -> None:
    assert parse("<r><Rows><id>A1</id></Rows></r>")[1] == {"Rows": {"id": "A1"}}


@pytest.mark.parametrize("nil", ["true", "1"])
def test_nil_is_none(nil: str) -> None:
    assert parse(f'<r><due x:nil="{nil}"/></r>')[1] == {"due": None}


def test_empty_rows_differ_from_missing_rows() -> None:
    assert parse("<r><Rows/></r>")[1] == {"Rows": ""}
    assert parse("<r><code>0</code></r>")[1] == {"code": "0"}


def test_fault_is_named() -> None:
    name, content = parse("<s:Fault><faultstring>no</faultstring></s:Fault>")
    assert (name, content) == ("Fault", {"faultstring": "no"})


ENTITY = (
    '<?xml version="1.0"?><!DOCTYPE s [<!ENTITY p "private">]>'
    "<Envelope><Body><r>&p;</r></Body></Envelope>"
)


@pytest.mark.parametrize(
    "body",
    [
        ENTITY,
        "<Envelope><Body><r>private</r></Body>",
        "<Envelope><Header>private</Header></Envelope>",
        "<Envelope><Body/></Envelope>",
        "<html><body><p>private</p></body></html>",
        "<!DOCTYPE html><html><body>private<br></body></html>",
        '<?xml version="1.0" encoding="private"?><Envelope/>',
        "<Envelope><Body>" + "<a>" * 5000 + "</a>" * 5000 + "</Body></Envelope>",
        "",
    ],
    ids=[
        "entity",
        "broken",
        "no body",
        "empty body",
        "xhtml",
        "html",
        "unknown encoding",
        "too deep",
        "nothing",
    ],
)
def test_unreadable(body: str) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse_soap(httpx.Response(200, content=body.encode()))
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "private" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "answer",
    [
        "<r>private<a/></r>",
        "<r><a/>private</r>",
        "<r><a/> <b/>private<c/></r>",
        "<r><Rows>private<id>1</id></Rows></r>",
        '<r><a x:nil="true">private</a></r>',
        '<r><a x:nil="1"><b>private</b></a></r>',
    ],
    ids=["text before", "tail", "tail between", "nested", "nil with text", "nil with child"],
)
def test_content_that_would_be_dropped(answer: str) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse(answer)
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "private" not in "".join(traceback.format_exception(caught.value))


def test_whitespace_is_no_content() -> None:
    answer = '<r>\n  <a x:nil="true"> \n </a>\n  <b>1</b>\n</r>'
    assert parse(answer)[1] == {"a": None, "b": "1"}


@pytest.mark.parametrize(
    "answer",
    ["private<r/>", "<r/>private", "<r/><q>private</q>", "<r/><s:Fault/>"],
    ids=["text before", "text after", "two answers", "answer and fault"],
)
def test_a_body_with_more_than_one_answer(answer: str) -> None:
    with pytest.raises(ConnectorError) as caught:
        parse(answer)
    assert caught.value.category is ErrorCategory.FORMAT_CHANGED
    assert "private" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (ENVELOPE.format("<s:Fault/>"), True),
        (ENVELOPE.format("<s:Fault>text<a/></s:Fault>"), True),
        (ENVELOPE.format("<r/><s:Fault/>"), True),
        (ENVELOPE.format("<r><Fault/></r>"), False),
        ("<Fault/>", False),
        ("<html><body><Fault/></body></html>", False),
        ("broken", False),
        (ENTITY, False),
        ("", False),
    ],
)
def test_a_fault_is_recognised_whatever_it_holds(body: str, expected: bool) -> None:
    assert is_fault(httpx.Response(500, content=body.encode())) is expected
