import asyncio
import io
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import httpx
import pytest

from bill_collector.domain.bills import today_in_bucharest
from bill_collector.domain.money import Money
from bill_collector.logs import _MOST_KINDS, SafeLogger, _Limit, configure_logging

THIRD_PARTY = ("httpx", "httpcore", "sqlalchemy", "asyncio", "uvicorn.access")


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    names = ("", "uvicorn", "uvicorn.error", "sqlalchemy.engine", *THIRD_PARTY)
    saved = {}
    for name in names:
        logger = logging.getLogger(name)
        saved[name] = (logger.level, list(logger.handlers), logger.propagate)
    yield
    for name, (level, handlers, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers = handlers
        logger.propagate = propagate


@pytest.fixture
def output() -> io.StringIO:
    stream = io.StringIO()
    configure_logging(logging.DEBUG, stream)
    return stream


def status_error() -> httpx.HTTPStatusError:
    request = httpx.Request(
        "POST",
        "https://ppcenergy.ro/login?token=query-s3cret",
        headers={"Authorization": "Bearer header-s3cret"},
        content=b"body-s3cret",
    )
    response = httpx.Response(500, request=request, content=b"response-s3cret")
    return httpx.HTTPStatusError(f"error for {request.url}", request=request, response=response)


def raise_status_error() -> None:
    try:
        raise KeyError("cause-s3cret")
    except KeyError as cause:
        raise status_error() from cause


@pytest.mark.parametrize("name", ["bill_collector.test", "uvicorn.error", "asyncio"])
def test_exceptions_are_logged_without_their_message(output: io.StringIO, name: str) -> None:
    try:
        raise_status_error()
    except httpx.HTTPStatusError:
        logging.getLogger(name).exception("check failed")
    text = output.getvalue()
    assert "HTTPStatusError" in text and "KeyError" in text and "check failed" in text
    assert "s3cret" not in text and "ppcenergy" not in text
    assert text.count("\n") == 1


def test_project_frames_are_named(output: io.StringIO) -> None:
    try:
        Money.parse("s3cret", "RON", decimal=",")
    except ValueError:
        logging.getLogger("bill_collector.test").exception("parse failed")
    text = output.getvalue()
    assert "ValueError at domain/money.py:" in text
    assert "s3cret" not in text and "test_logs" not in text


def test_exception_passed_as_message_or_argument(output: io.StringIO) -> None:
    log = logging.getLogger("bill_collector.test")
    log.error("failed: %s", status_error())
    log.error(status_error())
    assert "s3cret" not in output.getvalue()
    assert output.getvalue().count("HTTPStatusError") == 2


def test_third_party_messages_keep_only_the_first_line_of_the_template(
    output: io.StringIO,
) -> None:
    log = logging.getLogger("asyncio")
    log.error("Task exception was never retrieved\nfuture: <Task s3cret>")
    log.error("request %s failed", "s3cret")
    log.error({"s3cret": 1})
    assert "Task exception was never retrieved" in output.getvalue()
    assert "s3cret" not in output.getvalue()


def test_asyncio_unretrieved_exception(output: io.StringIO) -> None:
    async def run() -> None:
        loop = asyncio.get_running_loop()
        loop.call_exception_handler({"message": "boom", "exception": status_error()})

    asyncio.run(run())
    assert "boom" in output.getvalue() and "s3cret" not in output.getvalue()


@pytest.mark.parametrize("root", [logging.DEBUG, logging.INFO, logging.ERROR])
def test_third_party_loggers_are_never_chatty(root: int) -> None:
    logging.getLogger("uvicorn.access").addHandler(logging.StreamHandler(io.StringIO()))
    logging.getLogger("sqlalchemy.engine").setLevel(logging.DEBUG)
    configure_logging(root, io.StringIO())
    for name in (*THIRD_PARTY, "sqlalchemy.engine"):
        assert logging.getLogger(name).getEffectiveLevel() == max(root, logging.WARNING), name
    assert logging.getLogger("uvicorn.access").handlers == []


def test_configure_logging_twice_writes_once(output: io.StringIO) -> None:
    second = io.StringIO()
    configure_logging(logging.INFO, second)
    logging.getLogger("bill_collector.test").warning("once")
    assert second.getvalue().count("once") == 1 and output.getvalue() == ""


@pytest.mark.parametrize(
    "name, message",
    [
        (
            "bill_collector.vault",
            "could not finish the key rotation in the keychain; will try again",
        ),
        (
            "bill_collector.storage.repo",
            "data folder belongs to another user and is open to others; mode unchanged",
        ),
    ],
)
def test_project_warnings_get_through(output: io.StringIO, name: str, message: str) -> None:
    logging.getLogger(name).warning(message)
    assert message in output.getvalue()


def test_a_bad_log_call_does_not_print_its_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    # Configured here, so that pytest's own capturing handler is not there to object.
    output = io.StringIO()
    configure_logging(logging.DEBUG, output)
    logging.getLogger("bill_collector.test").warning("%d bills", "s3cret")
    assert "%d bills" in output.getvalue()
    assert "s3cret" not in output.getvalue() + capsys.readouterr().err


def safe(strict: bool) -> SafeLogger:
    return SafeLogger(logging.getLogger("bill_collector.test"), strict=strict)


def test_allowed_fields(output: io.StringIO) -> None:
    safe(True).info(
        "checked",
        account="a1",
        connector="ppc",
        category=None,
        outcome="ok",
        duration_ms=12,
        bills=3,
        status=200,
        attempt=1,
    )
    assert (
        "checked account=a1 connector=ppc category=None outcome=ok duration_ms=12 bills=3 "
        "status=200 attempt=1" in output.getvalue()
    )


@pytest.mark.parametrize(
    "call",
    [
        lambda log: log.info("checked", address="s3cret"),
        lambda log: log.info("checked", account=status_error()),
    ],
    ids=["field name", "value type"],
)
def test_other_fields_raise_when_strict_and_are_dropped_otherwise(
    output: io.StringIO, call: Callable[[SafeLogger], None]
) -> None:
    with pytest.raises(ValueError) as caught:
        call(safe(True))
    assert "s3cret" not in str(caught.value)
    assert output.getvalue() == ""
    call(safe(False))
    assert "checked" in output.getvalue() and "s3cret" not in output.getvalue()


def test_values_cannot_forge_lines_or_fields(output: io.StringIO) -> None:
    safe(True).info("checked\nforged", account="a\r\nERROR forged\x1b[2K\u2028", outcome="x" * 200)
    safe(True).info("checked", account='a" outcome=ok')
    lines = output.getvalue().split("\n")
    assert len(lines) == 3 and lines[2] == ""
    assert "\x1b" not in output.getvalue() and "\u2028" not in output.getvalue()
    assert r"a\r\nERROR forged" in lines[0]
    assert "x" * 64 in lines[0] and "x" * 65 not in lines[0]
    assert r'account="a\" outcome=ok"' in lines[1]


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("s3cret")


@pytest.mark.parametrize(
    "message, args", [("value %s", (Unprintable(),)), (Unprintable(), ())], ids=["arg", "msg"]
)
def test_a_failing_str_does_not_reach_logging_error_report(
    capsys: pytest.CaptureFixture[str], message: object, args: tuple[object, ...]
) -> None:
    output = io.StringIO()
    configure_logging(logging.DEBUG, output)
    logging.getLogger("bill_collector.test").warning(message, *args)
    assert "WARNING" in output.getvalue()
    assert "s3cret" not in output.getvalue() + capsys.readouterr().err


def test_a_library_cannot_be_made_to_fill_the_log(
    output: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr("bill_collector.logs.monotonic", lambda: now)
    logger = logging.getLogger("uvicorn.error")

    def flood(times: int) -> list[str]:
        output.truncate(0)
        output.seek(0)
        for number in range(times):
            logger.warning(f"refused {number}")
        logger.warning("something else")
        return output.getvalue().splitlines()

    lines = flood(5000)
    assert len(lines) == 11
    assert "refused 0" in lines[0]
    assert lines[9].endswith("(more of these are left out for an hour)")
    assert "something else" in lines[10]

    now += 3601
    lines = flood(3)
    assert len(lines) == 4
    assert lines[0].endswith("refused 0 (4990 of these were left out before)")
    assert "left out" not in lines[1]


def test_failed_requests_are_limited_but_our_own_events_are_not(output: io.StringIO) -> None:
    for _ in range(50):
        logging.getLogger("bill_collector.web.shield").error("request failed")
        SafeLogger().info("sign-in succeeded")
    assert output.getvalue().count("request failed") == 10
    assert output.getvalue().count("sign-in succeeded") == 50


def fail_with(error: Callable[[], object]) -> None:
    """What the web application does with a request that fails."""
    try:
        error()
    except Exception:
        logging.getLogger("bill_collector.web.shield").exception("request failed")


def test_many_failures_of_one_kind_do_not_hide_another(output: io.StringIO) -> None:
    def one_place() -> object:
        return Money.parse("s3cret", "RON", decimal=",")

    def another_place() -> object:
        # The same type, from other code.
        return today_in_bucharest(datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None))

    def another_type() -> object:
        raise KeyError("s3cret")

    for _ in range(50):
        fail_with(one_place)
    for error in (another_place, another_type):
        fail_with(error)
    lines = output.getvalue().splitlines()
    assert len(lines) == 12
    assert lines[9].endswith("(more of these are left out for an hour)")
    assert "ValueError at domain/bills.py" in lines[10] and "KeyError" in lines[11]
    assert "s3cret" not in output.getvalue()


def test_the_number_of_kinds_of_failures_is_bounded(
    output: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr("bill_collector.logs.monotonic", lambda: now)
    [limit] = [item for item in logging.getLogger().handlers[0].filters if isinstance(item, _Limit)]

    def flood() -> int:
        output.truncate(0)
        output.seek(0)
        for number in range(3 * _MOST_KINDS):

            def raise_new_type(name: str = f"Error{number}") -> object:
                raise type(name, (Exception,), {})

            fail_with(raise_new_type)
        return len(output.getvalue().splitlines())

    # The rest share one limit of ten.
    assert flood() == _MOST_KINDS + 10
    assert len(limit._counts) == _MOST_KINDS + 1
    # After an hour there is room for others again.
    now += 3601
    assert flood() == _MOST_KINDS + 10
    assert len(limit._counts) == _MOST_KINDS + 1
