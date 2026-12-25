from datetime import UTC, datetime, timedelta

from bill_collector.attempts import Attempts

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


def test_a_clock_that_was_ahead_does_not_block_for_longer() -> None:
    now = NOW + timedelta(hours=5)
    attempts = Attempts(lambda: now)
    for _ in range(3):
        attempts.add("account")
    now = NOW
    limit = attempts.limit("account")
    # They still count, but only as if they had just been made.
    assert limit is not None and limit.until == NOW + timedelta(minutes=15)
    now = NOW + timedelta(minutes=15)
    assert attempts.limit("account") is None
