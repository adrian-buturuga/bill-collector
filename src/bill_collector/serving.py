"""Runs the web server and the scheduler together, and ends them together.

A check that is cut off may already have used up a login token, so stopping waits until the
running ones are recorded.
"""

import asyncio
import logging
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from types import FrameType, TracebackType
from typing import Any, Protocol, Self

import uvicorn

_log = logging.getLogger(__name__)

# Ctrl+C, "docker stop", a closed terminal, and Ctrl+Break or a closed window on Windows.
_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK")


class CannotListenError(Exception):
    """The web server could not use its address and port."""


class StoppedUnexpectedlyError(Exception):
    """The web server or the scheduler ended although nobody asked for it."""


class StopSignals:
    """Turns the signals that ask a program to end into an event.

    Before :meth:`listen` they raise ``KeyboardInterrupt``. Without that, the first process of
    a container would not react to SIGTERM at all while it starts.
    """

    def __init__(self) -> None:
        """Change nothing until used as a context manager."""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = asyncio.Event()
        self._previous: dict[signal.Signals, Any] = {}

    def __enter__(self) -> Self:
        """Take over the signals; only possible in the main thread."""
        for name in _SIGNALS:
            number = getattr(signal, name, None)
            # Ignored on purpose, for example by nohup.
            if number is not None and signal.getsignal(number) is not signal.SIG_IGN:
                self._previous[number] = signal.signal(number, self._handle)
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Give the signals back."""
        for number, handler in self._previous.items():
            signal.signal(number, handler)

    def _handle(self, number: int, frame: FrameType | None) -> None:
        if self._loop is None:
            raise KeyboardInterrupt
        # Asking again changes nothing. Once the loop is closed there is nothing to stop.
        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._stop.set)

    def listen(self) -> asyncio.Event:
        """The event that is set on a signal; call it inside the running loop."""
        self._loop = asyncio.get_running_loop()
        return self._stop


class Checks(Protocol):
    """The part of the scheduler that is needed here."""

    async def run(self, stop: asyncio.Event) -> None:
        """Start checks until ``stop`` is set, then see the running ones through."""


class _Server(uvicorn.Server):
    """A web server that says when it is ready and leaves signals to :class:`StopSignals`."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    async def startup(self, sockets: Any = None) -> None:
        await super().startup(sockets)
        self.ready.set()

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The original would end the process as soon as the web server alone is done.
        yield

    async def serve(self, sockets: Any = None) -> None:
        try:
            await super().serve(sockets)
        except SystemExit:
            raise CannotListenError from None
        finally:
            # Still open if it failed. While the scheduler ends, nobody should wait here.
            for listener in getattr(self, "servers", ()):
                listener.close()


async def _any_of(*waits: asyncio.Future[Any]) -> None:
    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)


def _raise_failure(tasks: list[asyncio.Task[None]], requested: bool) -> None:
    errors = [error for task in tasks if (error := task.exception()) is not None]
    for error in errors:
        if isinstance(error, CannotListenError):
            raise error
        # The formatter writes the type and our own frames, never the message.
        _log.error("the web server or the scheduler failed", exc_info=error)
    if errors or not requested:
        raise StoppedUnexpectedlyError


async def serve_together(
    config: uvicorn.Config,
    scheduler: Checks,
    signals: StopSignals,
    *,
    on_ready: Callable[[], None],
    on_stop: Callable[[], None],
) -> None:
    """Serve and check until a signal asks to stop.

    Nothing is checked before the web server listens. If one of the two ends by itself, the
    other is stopped properly and an error is raised.
    """
    stop = signals.listen()
    server = _Server(config)
    asked = asyncio.create_task(stop.wait())
    ready = asyncio.create_task(server.ready.wait())
    tasks = [asyncio.create_task(server.serve())]
    try:
        await _any_of(asked, ready, *tasks)
        if ready.done() and not asked.done():
            on_ready()
            tasks.append(asyncio.create_task(scheduler.run(stop)))
            await _any_of(asked, *tasks)
        requested = stop.is_set()
        if requested:
            on_stop()
    finally:
        stop.set()
        server.should_exit = True
        await asyncio.wait(tasks)
        for helper in (asked, ready):
            helper.cancel()
    _raise_failure(tasks, requested)
