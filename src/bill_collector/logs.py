"""Logging that cannot carry secrets, response content or forged lines.

This project's own messages must be constant text or go through :class:`SafeLogger`. Of an
exception only its type and this project's frames are written, and of another library's
message only the first line of its template.
"""

import logging
import sys
import traceback
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

_PACKAGE = Path(__file__).parent
_FIELDS = frozenset(
    {"account", "connector", "category", "outcome", "duration_ms", "bills", "status", "attempt"}
)
_VALUE_LIMIT = 64
_TEMPLATE_LIMIT = 200

# These print URLs, rows of the database or request details when allowed to be chatty.
_THIRD_PARTY = ("httpx", "httpcore", "sqlalchemy", "asyncio", "uvicorn.access")
# Their progress reports say nothing once the values are left out of them.
_NOISY = ("alembic", "uvicorn.error")


def _escape(text: str) -> str:
    """Make every control, separator and direction character visible."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _value(value: object) -> str:
    text = str(value)[:_VALUE_LIMIT]
    if any(c in text for c in ' "='):
        # Quoted, so that a value cannot pass for further fields.
        text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return _escape(text)


class SafeLogger:
    """Writes events with a fixed set of fields."""

    def __init__(self, logger: logging.Logger | None = None, *, strict: bool = False) -> None:
        """``strict`` is for tests: refuse a disallowed field instead of dropping it."""
        self._logger = logger or logging.getLogger("bill_collector.events")
        self._strict = strict

    def info(self, event: str, **fields: object) -> None:
        """Log an event; only the allowed field names with plain values are written."""
        parts = [_value(event)]
        for name, value in fields.items():
            if name in _FIELDS and isinstance(value, str | int | float | None):
                parts.append(f"{name}={_value(value)}")
            elif self._strict:
                raise ValueError(f"field {_value(name)} may not be logged with this value")
        self._logger.info(" ".join(parts))


def _frames(error: BaseException) -> str:
    """Where in this project the error passed, innermost last."""
    places = []
    for frame in traceback.extract_tb(error.__traceback__):
        path = Path(frame.filename)
        if path.is_relative_to(_PACKAGE):
            places.append(f"{path.relative_to(_PACKAGE).as_posix()}:{frame.lineno}")
    return f" at {', '.join(places)}" if places else ""


def _describe(error: BaseException) -> str:
    """The types in the chain of an exception, never their messages."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(type(current).__name__ + _frames(current))
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return " <- ".join(parts)


def _is_ours(name: str) -> bool:
    return name == "bill_collector" or name.startswith("bill_collector.")


def _without_exception(value: object) -> object:
    return type(value).__name__ if isinstance(value, BaseException) else value


def _own_message(record: logging.LogRecord) -> str:
    message = _without_exception(record.msg)
    args = record.args
    if isinstance(args, Mapping):
        args = {key: _without_exception(value) for key, value in args.items()}
    elif args:
        args = tuple(map(_without_exception, args))
    try:
        text = str(message)
        return text % args if args else text
    except Exception:
        # Anything may fail here, and logging's own error report would print the arguments.
        return message if isinstance(message, str) else type(message).__name__


def _foreign_message(record: logging.LogRecord) -> str:
    """Libraries put values into arguments and into later lines, such as tracebacks."""
    if not isinstance(record.msg, str):
        return type(record.msg).__name__
    return record.msg.partition("\n")[0][:_TEMPLATE_LIMIT]


class _Formatter(logging.Formatter):
    """One line per record. Ignores the traceback text other formatters may have cached."""

    def format(self, record: logging.LogRecord) -> str:
        message = _own_message(record) if _is_ours(record.name) else _foreign_message(record)
        line = f"{self.formatTime(record)} {record.levelname} {record.name} {_escape(message)}"
        if record.exc_info and record.exc_info[1] is not None:
            line += f" [{_describe(record.exc_info[1])}]"
        return line


def configure_logging(level: int = logging.INFO, stream: TextIO | None = None) -> None:
    """Send all logging through one safe handler, to standard error by default.

    A server started afterwards must not apply its own logging configuration.
    """
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(_Formatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    # Anything already set on these, or on their children, would bypass the handler or level.
    children = [
        name
        for name in logging.root.manager.loggerDict
        if name.startswith(tuple(f"{parent}." for parent in (*_THIRD_PARTY, "uvicorn")))
    ]
    for name in (*_THIRD_PARTY, "uvicorn", *children):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
        logger.setLevel(logging.NOTSET)
    for name in (*_THIRD_PARTY, *_NOISY):
        logging.getLogger(name).setLevel(max(level, logging.WARNING))
