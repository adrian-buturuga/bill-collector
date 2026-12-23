"""Pages from templates, and the cookies that go with them."""

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlencode

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from bill_collector.web.translations import (
    LANGUAGES,
    Translator,
    load_translators,
    preferred_language,
)

_YEAR = 365 * 24 * 60 * 60

# HTMX leaves an element alone unless told otherwise, so an error replaces the whole content.
_WHOLE_CONTENT = {"HX-Retarget": "main", "HX-Reselect": "main", "HX-Reswap": "outerHTML"}
# About this one request, so not part of a link to the same page.
PASSING = frozenset({"about", "lang", "notice", "poll"})
_LONGEST_TEXT = 120

_ERRORS = {
    400: "error.bad_request",
    401: "error.signed_out",
    403: "error.refused",
    404: "error.not_found",
    405: "error.not_allowed",
    409: "error.already_set_up",
    413: "error.too_large",
}


def is_htmx(request: Request) -> bool:
    """Whether HTMX asks, which only changes how much of a page is needed."""
    return request.headers.get("hx-request") == "true"


def page_address(request: Request, **changes: object) -> str:
    """The path and query of a page without what only concerned this request."""
    kept = [(k, v) for k, v in request.query_params.multi_items() if k not in PASSING]
    query = urlencode([*kept, *changes.items()])
    return request.url.path + (f"?{query}" if query else "")


def clean(text: str) -> str:
    """Provider text for display: no invisible or direction characters, and not endless."""
    spaced = "".join(" " if c.isspace() else c for c in text)
    visible = " ".join("".join(c for c in spaced if c.isprintable()).split())
    return visible if len(visible) <= _LONGEST_TEXT else visible[: _LONGEST_TEXT - 1] + "…"


class Cookies:
    """Reads and sets this application's cookies with the attributes they all share."""

    def __init__(self, *, secure: bool) -> None:
        """``secure`` when browsers reach the application over HTTPS."""
        self._secure = secure

    def name(self, purpose: str) -> str:
        """The full name. Browsers refuse ``__Host-`` cookies set by any other host."""
        return ("__Host-" if self._secure else "") + f"bill_collector_{purpose}"

    def get(self, request: Request, purpose: str) -> str | None:
        """The value the browser sent."""
        return request.cookies.get(self.name(purpose))

    def set(
        self, response: Response, purpose: str, value: str, *, max_age: int | None = None
    ) -> None:
        """Set a cookie that scripts and other sites cannot use."""
        response.set_cookie(
            self.name(purpose),
            value,
            max_age=max_age,
            secure=self._secure,
            httponly=True,
            samesite="strict",
        )

    def delete(self, response: Response, purpose: str) -> None:
        """Remove a cookie; the attributes must match for the browser to obey."""
        response.delete_cookie(
            self.name(purpose), secure=self._secure, httponly=True, samesite="strict"
        )


class Renderer:
    """Turns templates into responses in the visitor's language."""

    def __init__(self, cookies: Cookies) -> None:
        """Load the texts; templates escape every value."""
        self._cookies = cookies
        self._translators = load_translators()
        self._templates = Environment(
            loader=FileSystemLoader(Path(__file__).parent / "templates"),
            autoescape=True,
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._templates.filters["clean"] = clean

    def translator(self, request: Request) -> Translator:
        """Texts in the language just chosen, chosen earlier, or preferred by the browser."""
        chosen = request.query_params.get("lang", "")
        if chosen not in LANGUAGES:
            chosen = self._cookies.get(request, "language") or ""
        if chosen not in LANGUAGES:
            chosen = preferred_language(request.headers.get("accept-language", ""))
        return self._translators[chosen]

    def page(
        self,
        request: Request,
        template: str,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        **values: object,
    ) -> HTMLResponse:
        """Render a page. ``?lang=`` on any page also stores the choice."""
        t = self.translator(request)
        session = getattr(request.state, "session", None)
        html = self._templates.get_template(template).render(
            t=t,
            csrf_token=session.csrf_token if session else None,
            languages=[
                (code, name, "?" + page_address(request, lang=code).partition("?")[2])
                for code, name in LANGUAGES.items()
            ],
            path=request.url.path,
            **values,
        )
        response = HTMLResponse(html, status, headers)
        if request.query_params.get("lang") == t.language:
            self._cookies.set(response, "language", t.language, max_age=_YEAR)
        return response

    def error(
        self, request: Request, status: int, headers: Mapping[str, str] | None = None
    ) -> Response:
        """A page for a failed request that says nothing about the cause."""
        t = self.translator(request)
        general = "error.server" if status >= 500 else "error.bad_request"
        message = t(_ERRORS.get(status, general))
        if is_htmx(request):
            headers = {**(headers or {}), **_WHOLE_CONTENT}
        return self.page(request, "error.html", status=status, headers=headers, message=message)
