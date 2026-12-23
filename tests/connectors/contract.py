"""Behaviour every connector must have, run against simulated responses.

A test class for a connector subclasses :class:`ConnectorContract` and supplies the
connector, its credentials and the provider's responses. The suite supplies the failures
that look the same everywhere: 429, 5xx and an unexpected page.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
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


FAILURES = [
    pytest.param(rate_limited, ErrorCategory.RATE_LIMITED, id="429"),
    pytest.param(server_error, ErrorCategory.PROVIDER_UNAVAILABLE, id="5xx"),
    pytest.param(unexpected_page, ErrorCategory.FORMAT_CHANGED, id="unexpected page"),
]


class ConnectorContract:
    """Subclass as ``Test...`` and override the first five methods."""

    rotates_tokens = True
    """Set to ``False`` if fetch and refresh never replace a token."""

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

    def test_login_then_fetch(self) -> None:
        harness, session = self._signed_in()
        snapshot = self._fetch(harness, session)
        assert snapshot.complete and snapshot.locations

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

    @pytest.mark.parametrize("handler, category", FAILURES)
    def test_failure_while_signing_in(self, handler: Handler, category: ErrorCategory) -> None:
        harness = self._harness()
        harness.handler = handler
        with pytest.raises(ConnectorError) as caught:
            harness.run(lambda ctx: self.sign_in(harness.connector, ctx, self.credentials()))
        assert caught.value.category is category

    @pytest.mark.parametrize("handler, category", FAILURES)
    def test_failure_while_fetching(self, handler: Handler, category: ErrorCategory) -> None:
        harness, session = self._signed_in()
        harness.handler = handler
        with pytest.raises(ConnectorError) as caught:
            self._fetch(harness, session)
        assert caught.value.category is category

    def test_rotated_tokens_are_saved_before_the_next_request(self) -> None:
        harness, session = self._signed_in()
        first = len(harness.requests)
        self._fetch(harness, session)
        issued = 0
        for index in range(first, len(harness.responses)):
            token = self.issued_token(harness.responses[index])
            if token is None:
                continue
            issued += 1
            # Saved after this request was made and before the one after it.
            assert any(
                made == index + 1 and _contains(saved, token) for made, saved in harness.saved
            )
        assert bool(issued) is self.rotates_tokens
