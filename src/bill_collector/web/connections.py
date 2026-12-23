"""Connections that visitors cannot keep without using them.

Uvicorn waits for ever for the end of a request that has begun, or for one that never begins,
and each of them takes memory. Anybody who reaches the port could use up all of it that way.
"""

import asyncio

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

# Seconds for a visitor to send a whole request, or to take in what we sent. No page or form of
# ours is larger than about 100 KiB.
PATIENCE = 20.0
# Connections at a time. A browser opens about six, and there is one administrator.
MOST = 200


class LimitedConnection(H11Protocol):
    """Ends a connection when it is the visitor who has kept us waiting for too long."""

    _timer: asyncio.TimerHandle | None = None
    _is_blocked = False

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        """Take the connection, unless there are too many."""
        super().connection_made(transport)
        if len(self.connections) > MOST:
            transport.abort()
            return
        self._watch()

    def connection_lost(self, exc: Exception | None) -> None:
        """Nothing to wait for any more."""
        self._stop_timer()
        super().connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        """The time does not start anew with each piece of a request."""
        super().data_received(data)
        self._watch()

    def pause_writing(self) -> None:
        """The visitor does not take in what we send."""
        super().pause_writing()
        self._is_blocked = True
        self._watch()

    def resume_writing(self) -> None:
        """The visitor has caught up."""
        super().resume_writing()
        self._is_blocked = False
        self._watch()

    def on_response_complete(self) -> None:
        """What is left to send before the connection closes must not take for ever either."""
        super().on_response_complete()
        self._watch()

    def timeout_keep_alive_handler(self) -> None:
        """Uvicorn closes an idle connection, which waits for the rest to be sent."""
        super().timeout_keep_alive_handler()
        self._watch()

    def _watch(self) -> None:
        """Let the time run while it is the visitor's turn."""
        # It is IDLE after an answer too, but then Uvicorn's own shorter limit comes first.
        is_receiving = self.conn.their_state in (h11.IDLE, h11.SEND_BODY)
        if not (is_receiving or self._is_blocked or self.transport.is_closing()):
            self._stop_timer()
        elif self._timer is None:
            self._timer = self.loop.call_later(PATIENCE, self.transport.abort)

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
