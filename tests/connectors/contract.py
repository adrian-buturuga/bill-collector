"""Behaviour every connector must have, run against simulated responses.

A test class for a connector subclasses :class:`ConnectorContract` and supplies the
connector, its credentials and the provider's responses. The suite supplies the failures
that look the same everywhere: 429, 5xx, an unexpected page and a bot page.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from typing import Any

import httpx
import pytest

from bill_collector.connectors.base import (
    Challenge,
    Connector,
    ConnectorError,
    Context,
    Credentials,
    ErrorCategory,
    Session,
    SessionExpired,
    Snapshot,
)
from bill_collector.connectors.http import restricted_client
from bill_collector.logs import SafeLogger

NOW = datetime(2026, 3, 15, 12, tzinfo=UTC)
Handler = Callable[[httpx.Request], httpx.Response]
type Start[T] = Callable[[], tuple["Harness", Callable[[], T]]]
"""Makes a fresh harness and the operation to run on it."""


class Harness:
    """A real restricted client over responses that a test can swap at any time."""

    def __init__(self, connector: Connector, handler: Handler) -> None:
        self.connector = connector
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.responses: list[httpx.Response] = []
        self.saved: list[tuple[int, Session]] = []
        """Each saved session with the number of requests made before it."""

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.handler(request)
        self.responses.append(response)
        return response

    def run[T](self, action: Callable[[Context], Awaitable[T]]) -> T:
        async def run() -> T:
            transport = httpx.MockTransport(self._handle)
            hosts = self.connector.manifest.hosts
            async with restricted_client(hosts, transport=transport) as client:
                context = Context(
                    http=client,
                    log=SafeLogger(strict=True),
                    now=lambda: NOW,
                    save_session=lambda session: self.saved.append(
                        (len(self.requests), dict(session))
                    ),
                )
                return await action(context)

        return asyncio.run(run())


def _contains(value: Any, token: str) -> bool:
    if isinstance(value, dict):
        return any(_contains(item, token) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_contains(item, token) for item in value)
    return bool(value == token)


def rate_limited(request: httpx.Request) -> httpx.Response:
    return httpx.Response(429)


def server_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(502)


def unexpected_page(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, html="<html><body>Maintenance</body></html>")


def empty_object(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={})


def blocked_page(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, html="<html><body>Incapsula incident</body></html>")


def captcha_page(request: httpx.Request) -> httpx.Response:
    """A page that nobody expects and that asks for a captcha."""
    page = "<html><body><form><div class='g-recaptcha'></div></form></body></html>"
    return httpx.Response(200, html=page)


FAILURES = [
    pytest.param(rate_limited, ErrorCategory.RATE_LIMITED, id="429"),
    pytest.param(server_error, ErrorCategory.PROVIDER_UNAVAILABLE, id="5xx"),
    pytest.param(unexpected_page, ErrorCategory.FORMAT_CHANGED, id="unexpected page"),
    pytest.param(empty_object, ErrorCategory.FORMAT_CHANGED, id="empty object"),
    pytest.param(captcha_page, ErrorCategory.BLOCKED, id="captcha page"),
]


def _broken_request(harness: Harness, number: int, failing: Handler) -> Handler:
    """The harness's responses, except to its ``number``-th request."""
    working = harness.handler
    return lambda request: (failing if len(harness.requests) == number else working)(request)


def _break_each_request[T](
    start: Start[T], failing: Callable[[Connector, httpx.Request], httpx.Response]
) -> tuple[T, Iterator[tuple[int, Callable[[], T]]]]:
    """Run an operation whole, then again for each of its requests, with that one ``failing``.

    Returns the whole result, and the position and operation of each broken run.
    """
    harness, action = start()
    before = len(harness.requests)
    whole = action()
    count = len(harness.requests) - before
    assert count

    def broken() -> Iterator[tuple[int, Callable[[], T]]]:
        for position in range(1, count + 1):
            harness, action = start()
            number = len(harness.requests) + position
            answer = partial(failing, harness.connector)
            harness.handler = _broken_request(harness, number, answer)
            yield position, action

    return whole, broken()


class ConnectorContract:
    """Subclass as ``Test...`` and override the methods that raise ``NotImplementedError``."""

    supports_refresh = True
    """Set to ``False`` if ``refresh`` always raises :class:`SessionExpired`."""
    fetch_rotates_tokens = True
    """Set to ``False`` if no response to a fetch replaces a token."""
    refresh_rotates_tokens = True
    """Set to ``False`` if a refresh extends the session without replacing a token."""
    optional_fetch_requests: frozenset[int] = frozenset()
    """The requests of a fetch, counted from 1, that a complete snapshot does without."""

    def connector(self) -> Connector:
        raise NotImplementedError

    def credentials(self) -> Credentials:
        raise NotImplementedError

    def wrong_credentials(self) -> Credentials:
        raise NotImplementedError

    def respond(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        """The provider's answer when everything works."""
        raise NotImplementedError

    def respond_expired(self, connector: Connector, request: httpx.Request) -> httpx.Response:
        """The provider's answer to a session that is no longer valid."""
        raise NotImplementedError

    def issued_token(self, response: httpx.Response) -> str | None:
        """The new token a response hands out, if any."""
        raise NotImplementedError

    async def sign_in(
        self, connector: Connector, ctx: Context, credentials: Credentials
    ) -> Session:
        """Override for interactive connectors, answering each challenge."""
        result = await connector.login(ctx, credentials)
        assert not isinstance(result, Challenge)
        return result

    def _harness(self) -> Harness:
        connector = self.connector()
        return Harness(connector, lambda request: self.respond(connector, request))

    def _signed_in(self) -> tuple[Harness, Session]:
        harness = self._harness()
        session = harness.run(lambda ctx: self.sign_in(harness.connector, ctx, self.credentials()))
        return harness, session

    def _fetch(self, harness: Harness, session: Session) -> Snapshot:
        return harness.run(lambda ctx: harness.connector.fetch(ctx, session))

    def _refresh(self, harness: Harness, session: Session) -> Session:
        return harness.run(lambda ctx: harness.connector.refresh(ctx, session))

    def _fetching(self) -> tuple[Harness, Callable[[], Snapshot]]:
        harness, session = self._signed_in()
        return harness, partial(self._fetch, harness, session)

    def _require_refresh(self) -> None:
        if not self.supports_refresh:
            pytest.skip("the connector cannot refresh")

    def test_login_then_fetch(self) -> None:
        harness, session = self._signed_in()
        snapshot = self._fetch(harness, session)
        assert snapshot.complete
        assert any(location.bills for location in snapshot.locations)
        if harness.connector.manifest.unique_locations:
            # One account of the provider, named, and no location of another.
            assert snapshot.service is not None
            assert {item.provider_location_id for item in snapshot.locations} <= {snapshot.service}

    def test_a_choice_that_sends_a_code_says_so(self) -> None:
        harness = self._harness()
        connector, answer = harness.connector, harness.connector.answer

        async def watched(ctx: Context, challenge: Challenge, reply: str) -> Session | Challenge:
            result = await answer(ctx, challenge, reply)
            if challenge.kind == "choice" and isinstance(result, Challenge):
                assert result.kind != "code" or challenge.sends_code, "sends_code is missing"
            return result

        setattr(connector, "answer", watched)  # noqa: B010
        harness.run(lambda ctx: self.sign_in(connector, ctx, self.credentials()))

    def test_a_sign_in_without_fields_starts_without_a_request(self) -> None:
        harness = self._harness()
        if not harness.connector.manifest.fields:
            question = harness.run(lambda ctx: harness.connector.login(ctx, {}))
            assert isinstance(question, Challenge) and harness.requests == []

    def test_wrong_password(self) -> None:
        harness = self._harness()
        with pytest.raises(ConnectorError) as caught:
            harness.run(lambda ctx: self.sign_in(harness.connector, ctx, self.wrong_credentials()))
        assert caught.value.category is ErrorCategory.INVALID_CREDENTIALS

    def test_expired_session(self) -> None:
        harness, session = self._signed_in()
        harness.handler = lambda request: self.respond_expired(harness.connector, request)
        with pytest.raises(SessionExpired):
            self._fetch(harness, session)
        with pytest.raises(SessionExpired):
            self._refresh(harness, session)

    def test_refresh_then_fetch(self) -> None:
        harness, session = self._signed_in()
        if not self.supports_refresh:
            with pytest.raises(SessionExpired):
                self._refresh(harness, session)
            return
        snapshot = self._fetch(harness, self._refresh(harness, session))
        assert any(location.bills for location in snapshot.locations)

    @pytest.mark.parametrize("handler, category", FAILURES)
    def test_failure_while_signing_in(self, handler: Handler, category: ErrorCategory) -> None:
        harness = self._harness()
        harness.handler = handler
        with pytest.raises(ConnectorError) as caught:
            harness.run(lambda ctx: self.sign_in(harness.connector, ctx, self.credentials()))
        assert caught.value.category is category

    @pytest.mark.parametrize("handler, category", FAILURES)
    def test_failure_while_refreshing(self, handler: Handler, category: ErrorCategory) -> None:
        self._require_refresh()
        harness, session = self._signed_in()
        harness.handler = handler
        with pytest.raises(ConnectorError) as caught:
            self._refresh(harness, session)
        assert caught.value.category is category

    def _break_each_fetch_request(
        self,
        failing: Callable[[Connector, httpx.Request], httpx.Response],
        expected: Callable[[Exception], bool],
    ) -> None:
        """Fail one request of a fetch at a time.

        The fetch must raise the matching error or report an incomplete snapshot, which leaves
        out every location that could not be read in full. Retrying is the application's job,
        so a connector does not ask again by itself.
        """
        whole, broken = _break_each_request(self._fetching, failing)
        for position, fetch in broken:
            try:
                snapshot = fetch()
            except (ConnectorError, SessionExpired) as error:
                assert expected(error), f"request {position} of the fetch"
            else:
                may = position in self.optional_fetch_requests
                assert may or not snapshot.complete, f"request {position} of the fetch"
                damaged = [item for item in snapshot.locations if item not in whole.locations]
                assert not damaged, f"request {position} of the fetch: locations read in part"

    @pytest.mark.parametrize("handler, category", FAILURES)
    def test_failure_at_any_fetch_request(self, handler: Handler, category: ErrorCategory) -> None:
        self._break_each_fetch_request(
            lambda connector, request: handler(request),
            lambda error: isinstance(error, ConnectorError) and error.category is category,
        )

    def test_expiry_at_any_fetch_request(self) -> None:
        self._break_each_fetch_request(
            self.respond_expired, lambda error: isinstance(error, SessionExpired)
        )

    def _assert_blocked_at_every_request[T](self, start: Start[T]) -> None:
        """Answer one request of an operation at a time with a bot page."""
        _, broken = _break_each_request(start, lambda connector, request: blocked_page(request))
        for position, action in broken:
            with pytest.raises(ConnectorError) as caught:
                action()
            assert caught.value.category is ErrorCategory.BLOCKED, f"request {position}"

    def test_bot_page_while_signing_in(self) -> None:
        def start() -> tuple[Harness, Callable[[], object]]:
            harness = self._harness()
            sign_in = partial(self.sign_in, harness.connector, credentials=self.credentials())
            return harness, lambda: harness.run(lambda ctx: sign_in(ctx=ctx))

        self._assert_blocked_at_every_request(start)

    def test_bot_page_while_refreshing(self) -> None:
        self._require_refresh()

        def start() -> tuple[Harness, Callable[[], object]]:
            harness, session = self._signed_in()
            return harness, partial(self._refresh, harness, session)

        self._assert_blocked_at_every_request(start)

    def test_bot_page_while_fetching(self) -> None:
        self._assert_blocked_at_every_request(self._fetching)

    def _assert_saved_in_time(self, harness: Harness, first: int, rotates: bool) -> list[str]:
        """Every token handed out from request ``first`` on was saved before the next one."""
        tokens = []
        for index in range(first, len(harness.responses)):
            token = self.issued_token(harness.responses[index])
            if token is None:
                continue
            tokens.append(token)
            # Saved after this request was made and before the one after it.
            assert any(
                made == index + 1 and _contains(saved, token) for made, saved in harness.saved
            )
        assert bool(tokens) is rotates
        return tokens

    def test_fetched_tokens_are_saved_before_the_next_request(self) -> None:
        harness, session = self._signed_in()
        first = len(harness.requests)
        self._fetch(harness, session)
        self._assert_saved_in_time(harness, first, self.fetch_rotates_tokens)

    def test_refreshed_tokens_are_saved_before_the_next_request(self) -> None:
        self._require_refresh()
        harness, session = self._signed_in()
        first = len(harness.requests)
        renewed = self._refresh(harness, session)
        tokens = self._assert_saved_in_time(harness, first, self.refresh_rotates_tokens)
        assert not tokens or _contains(renewed, tokens[-1])
