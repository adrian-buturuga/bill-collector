"""A provider with web pages and cookies, as the shared parts are meant to be used."""

import json
from urllib.parse import parse_qs

import httpx
from contract import ConnectorContract

from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Field,
    Manifest,
    Reply,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.http import send
from bill_collector.connectors.pages import Element, cookies, parse, restore
from bill_collector.domain.bills import BillFacts, LocationFacts

URL = "https://pages.invalid"


def _sign_in_form(page: Element) -> list[Element]:
    return page.find_all("form", id="login")


class PagesConnector:
    _FIELDS = (Field("username", "connector.simulated.username", secret=False),)
    manifest = Manifest(
        id="pages", name="Pages", hosts=frozenset({"pages.invalid"}), fields=_FIELDS
    )

    async def _page(
        self, ctx: Context, path: str, mark: str, data: Credentials | None = None
    ) -> Element:
        def own_page(text: str) -> bool:
            page = parse(text)
            return bool(_sign_in_form(page) or page.find_all(id=mark))

        method = "GET" if data is None else "POST"
        response = await send(ctx.http, method, f"{URL}{path}", data=data, own_page=own_page)
        if response.status_code != 200:
            raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "http_status")
        page = parse(response.text)
        if not (_sign_in_form(page) or page.find_all(id=mark)):
            raise ConnectorError(ErrorCategory.FORMAT_CHANGED, "missing_fields")
        return page

    async def _signed_in_page(self, ctx: Context, path: str, mark: str) -> Element:
        before = cookies(ctx.http)
        page = await self._page(ctx, path, mark)
        if _sign_in_form(page):
            raise SessionExpired
        if cookies(ctx.http) != before:
            ctx.save_session({"cookies": cookies(ctx.http)})
        return page

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge:
        page = await self._page(ctx, "/login", "account", data=credentials)
        if _sign_in_form(page):
            raise ConnectorError(ErrorCategory.INVALID_CREDENTIALS, "rejected")
        return {"cookies": cookies(ctx.http)}

    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session:
        raise AssertionError("this provider asks nothing")

    async def refresh(self, ctx: Context, session: Session) -> Session:
        restore(ctx.http, session["cookies"], self.manifest.hosts)
        await self._signed_in_page(ctx, "/keep", "account")
        return {"cookies": cookies(ctx.http)}

    async def fetch(self, ctx: Context, session: Session) -> Snapshot:
        # Once: restoring again would undo what the provider renews on the way.
        restore(ctx.http, session["cookies"], self.manifest.hosts)
        page = await self._signed_in_page(ctx, "/addresses", "addresses")
        locations = []
        for address in page.find_all("li"):
            number = address.attributes["data-address"]
            bills = await self._signed_in_page(ctx, f"/bills/{number}", "bills")
            found = tuple(
                BillFacts(row.attributes["data-bill"], None, None, None, None, None)
                for row in bills.find_all("tr")
            )
            locations.append(LocationFacts(number, address.text, found))
        return Snapshot(tuple(locations), complete=True)


# Like a real site, every page loads the script of a captcha.
def _html(body: str, headers: dict[str, str] | None = None) -> httpx.Response:
    script = '<script src="https://www.google.com/recaptcha/api.js"></script>'
    return httpx.Response(
        200,
        html=f"<!DOCTYPE html><html><head>{script}</head><body>{body}</body></html>",
        headers=headers,
    )


SIGN_IN_PAGE = '<form id="login"><div class="g-recaptcha"></div></form>'


def _session_cookie(token: str) -> dict[str, str]:
    return {"set-cookie": f"sid={token}; Path=/; Secure; HttpOnly"}


class TestPages(ConnectorContract):
    def connector(self) -> Connector:
        return PagesConnector()

    def credentials(self) -> Credentials:
        return {"username": "demo", "password": "not-a-real-password"}

    def wrong_credentials(self) -> Credentials:
        return {"username": "demo", "password": "wrong"}

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login":
            typed = parse_qs(request.content.decode())
            if typed["password"] != ["not-a-real-password"]:
                return _html(SIGN_IN_PAGE)
            return _html('<div id="account"></div>', headers=_session_cookie("first"))
        if "sid=" not in request.headers.get("cookie", ""):
            return _html(SIGN_IN_PAGE)
        if path == "/keep":
            return _html('<div id="account"></div>', headers=_session_cookie("renewed"))
        if path == "/addresses":
            page = '<ul id="addresses"><li data-address="1">Home</li></ul>'
            return _html(page, headers=_session_cookie("fetched"))
        if "sid=fetched" not in request.headers["cookie"]:
            return _html(SIGN_IN_PAGE)
        return _html('<table id="bills"><tr data-bill="b1"></tr></table>')

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        return _html(SIGN_IN_PAGE)

    def issued_token(self, response: httpx.Response) -> str | None:
        found = response.headers.get("set-cookie")
        return None if found is None else found.split(";")[0].removeprefix("sid=")

    def test_the_session_is_plain_json(self) -> None:
        _, session = self._signed_in()
        assert json.loads(json.dumps(session)) == session
        assert [cookie["value"] for cookie in session["cookies"]] == ["first"]
