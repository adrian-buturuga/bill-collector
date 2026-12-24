"""Reading a provider's SOAP answer.

The handling of the envelope is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

from typing import Any

# Only the type is taken from the standard library; all parsing is done by defusedxml.
# nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from xml.etree.ElementTree import Element  # noqa: S405  # nosec B405 - the type only

import httpx
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring

from bill_collector.connectors.base import ConnectorError, ErrorCategory

_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"


def _name(element: Element) -> str:
    return element.tag.rpartition("}")[2]


def _data(element: Element) -> Any:
    """``None`` for nil, text for a leaf, else a dict in which a repeated name is a list.

    What has no place in that, text beside elements or content in a nil element, is refused
    rather than dropped.
    """
    text = (element.text or "").strip()
    if element.get(_NIL) in ("true", "1"):
        if text or len(element):
            raise ValueError("a nil element with content")
        return None
    if not len(element):
        return text
    if text or any((child.tail or "").strip() for child in element):
        raise ValueError("text beside elements")
    children: dict[str, list[Any]] = {}
    for child in element:
        children.setdefault(_name(child), []).append(_data(child))
    return {name: found[0] if len(found) == 1 else found for name, found in children.items()}


_UNREADABLE = (
    ParseError,
    DefusedXmlException,
    StopIteration,
    ValueError,
    LookupError,
    RecursionError,
)


def _body(response: httpx.Response) -> Element:
    root = fromstring(response.content)
    if _name(root) != "Envelope":
        raise ValueError("not an envelope")
    return next(node for node in root if _name(node) == "Body")


def _only_child(body: Element) -> Element:
    """The answer; anything beside it would be dropped, so it is refused."""
    (child,) = body
    if (body.text or "").strip() or (child.tail or "").strip():
        raise ValueError("text beside the answer")
    return child


def is_fault(response: httpx.Response) -> bool:
    """Whether this is a SOAP envelope with a fault, whatever the fault holds."""
    try:
        return any(_name(node) == "Fault" for node in _body(response))
    except _UNREADABLE:
        return False


def parse_soap(response: httpx.Response) -> tuple[str, Any]:
    """The name of the answer element, without its namespace, and its content.

    A fault is an answer named ``Fault``. Anything but a SOAP envelope with an answer in it
    means the provider's format changed.
    """
    try:
        answer = _only_child(_body(response))
        return _name(answer), _data(answer)
    except _UNREADABLE:
        pass
    raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "not_soap")
