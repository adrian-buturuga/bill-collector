"""What the providers with web pages share: their pages as trees, and their cookies.

A page comes from outside, so its elements, its depth and its pieces of text are limited. The
work grows in proportion to the length of the page.
"""

import time
from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.cookiejar import Cookie
from typing import Any

import httpx

MAX_ELEMENTS = 200_000
MAX_DEPTH = 200
# The parser hands over each stray "<" as a piece of its own, and each costs about a microsecond.
MAX_TEXTS = 1_000_000
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"}
    | {"track", "wbr"}
)
# These are often left open; the next one of the same name ends them.
_NOT_NESTED = frozenset({"dd", "dt", "li", "option", "p", "td", "th", "tr"})


class PageError(ValueError):
    """The page is too large, too broken up or too deeply nested to be read."""


@dataclass(slots=True)
class Element:
    """One element. ``text`` stands before its first child, ``tail`` after its end."""

    tag: str
    attributes: dict[str, str] = field(default_factory=dict, repr=False)
    children: list["Element"] = field(default_factory=list, repr=False)
    text: str = field(default="", repr=False)
    tail: str = field(default="", repr=False)

    def iter(self) -> Iterator["Element"]:
        """This element and everything inside it, in the order of the page."""
        waiting = [self]
        while waiting:
            element = waiting.pop()
            yield element
            waiting.extend(reversed(element.children))

    def texts(self) -> Iterator[str]:
        """Every text inside this element that is not blank, in the order of the page."""
        waiting: list[Element | str] = [self]
        while waiting:
            current = waiting.pop()
            if isinstance(current, str):
                if current.strip():
                    yield current
                continue
            for child in reversed(current.children):
                waiting += (child.tail, child)
            waiting.append(current.text)

    def find_all(
        self, tag: str | None = None, cls: str | None = None, **attributes: str
    ) -> list["Element"]:
        """The elements inside this one that have the tag, the class and the attributes."""
        found = self.iter()
        next(found)
        return [
            element
            for element in found
            if (tag is None or element.tag == tag)
            and (cls is None or cls in element.attributes.get("class", "").split())
            and all(element.attributes.get(key) == value for key, value in attributes.items())
        ]


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("[document]")
        self._stack = [self.root]
        self._open: Counter[str] = Counter()
        self._elements = 0
        self._pieces = 0
        # Texts are joined at the end: adding to a string again and again would be quadratic.
        self._texts: list[tuple[Element, bool, list[str]]] = []
        self._last: tuple[Element, bool] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _NOT_NESTED and self._stack[-1].tag == tag:
            self._close()
        element = self._add(tag, attrs)
        if tag not in _VOID:
            if len(self._stack) > MAX_DEPTH:
                raise PageError("too deeply nested")
            self._stack.append(element)
            self._open[tag] += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._add(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        # Without the count, many ends that match nothing would each search the whole stack.
        if self._open[tag]:
            while self._close().tag != tag:
                pass

    def handle_data(self, data: str) -> None:
        self._pieces += 1
        if self._pieces > MAX_TEXTS:
            raise PageError("too many pieces of text")
        current = self._stack[-1]
        place = (current.children[-1], True) if current.children else (current, False)
        if self._last is None or self._last[0] is not place[0] or self._last[1] != place[1]:
            self._last = place
            self._texts.append((*place, []))
        self._texts[-1][2].append(data)

    def _add(self, tag: str, attrs: list[tuple[str, str | None]]) -> Element:
        self._elements += 1
        if self._elements > MAX_ELEMENTS:
            raise PageError("too many elements")
        element = Element(tag, {key: value or "" for key, value in attrs})
        self._stack[-1].children.append(element)
        return element

    def _close(self) -> Element:
        element = self._stack.pop()
        self._open[element.tag] -= 1
        return element

    def finish(self) -> Element:
        self.close()
        for element, is_tail, parts in self._texts:
            if is_tail:
                element.tail += "".join(parts)
            else:
                element.text += "".join(parts)
        return self.root


def parse(text: str) -> Element:
    """The page as a tree under one element that stands for the document.

    Raises :class:`PageError` for more than ``MAX_ELEMENTS`` elements, ``MAX_DEPTH`` levels or
    ``MAX_TEXTS`` pieces of text.
    """
    builder = _Builder()
    builder.feed(text)
    return builder.finish()


def cookies(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """The client's cookies as plain values, to be stored with a session.

    A domain that starts with a dot includes the hosts under it. Any other was set by one
    host, but the jar is lenient and sends such a cookie to the hosts under that one as well.
    """
    return [
        {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path,
            "expiry": cookie.expires,
        }
        for cookie in client.cookies.jar
    ]


def _belongs(domain: str, hosts: Collection[str]) -> bool:
    """Whether a cookie of this domain is one of these hosts'."""
    domain = domain.lower()
    if not domain.startswith("."):
        return domain in hosts
    # The end of a name such as ".ro" is nobody's.
    parent = domain[1:]
    return "." in parent and any(host == parent or host.endswith(domain) for host in hosts)


def _is_whole(stored: object) -> bool:
    """Whether an entry has all that :func:`cookies` writes, each of its type."""
    return (
        isinstance(stored, dict)
        and all(isinstance(stored.get(key), str) for key in ("name", "domain", "path"))
        and "value" in stored
        and isinstance(stored["value"], str | None)
        and "expiry" in stored
        and type(stored["expiry"]) in (int, type(None))
    )


def restore(
    client: httpx.AsyncClient, cookies: list[dict[str, Any]], hosts: Collection[str]
) -> None:
    """Give a client the cookies that :func:`cookies` returned.

    Those of another host, the expired ones and damaged entries are dropped. To be called once,
    before the first request of an operation: it overwrites, so a later call would put back
    what the provider has renewed meanwhile.
    """
    allowed = {host.lower() for host in hosts}
    now = time.time()
    for stored in cookies:
        if not _is_whole(stored):
            continue
        domain, expiry = stored["domain"], stored["expiry"]
        if not _belongs(domain, allowed) or (expiry is not None and expiry <= now):
            continue
        dotted = domain.startswith(".")
        client.cookies.jar.set_cookie(
            Cookie(
                version=0,
                name=stored["name"],
                value=stored["value"],
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=dotted,
                domain_initial_dot=dotted,
                path=stored["path"],
                path_specified=True,
                # Nothing but HTTPS is spoken anyway.
                secure=True,
                expires=expiry,
                discard=expiry is None,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
