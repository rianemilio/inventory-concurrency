import logging

import pytest
from sqlalchemy.exc import DBAPIError

from app.db.retry import RetryPolicy, is_retryable, retry_async
from app.domain.errors import InsufficientStockError, OptimisticConflictError


class _FakeOrig(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("stmt", {}, _FakeOrig(sqlstate))


class _Flaky:
    """Fails with `error` for the first `failures` calls, then returns "ok"."""

    def __init__(self, failures: int, error: Exception) -> None:
        self.failures = failures
        self.error = error
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return "ok"


async def _no_sleep(_: float) -> None:
    return None


def test_ceiling_doubles_and_is_capped() -> None:
    policy = RetryPolicy(base_delay_ms=5, max_delay_ms=30)

    assert [policy.ceiling_ms(n) for n in (1, 2, 3, 4, 5, 10)] == [5, 10, 20, 30, 30, 30]


def test_only_transient_errors_are_retryable() -> None:
    assert is_retryable(OptimisticConflictError(1))
    assert is_retryable(_db_error("40001"))
    assert is_retryable(_db_error("40P01"))
    assert not is_retryable(_db_error("23514"))  # check violation: a bug, not a race
    assert not is_retryable(InsufficientStockError(1, 5, 2))
    assert not is_retryable(ValueError("boom"))


async def test_returns_immediately_when_nothing_fails() -> None:
    operation = _Flaky(0, OptimisticConflictError(1))

    assert await retry_async(operation, RetryPolicy(), sleep=_no_sleep) == "ok"
    assert operation.calls == 1


async def test_retries_until_success() -> None:
    operation = _Flaky(3, OptimisticConflictError(1))

    assert await retry_async(operation, RetryPolicy(), sleep=_no_sleep) == "ok"
    assert operation.calls == 4


async def test_gives_up_after_max_retries_and_raises_the_last_error() -> None:
    operation = _Flaky(100, OptimisticConflictError(7))

    with pytest.raises(OptimisticConflictError):
        await retry_async(operation, RetryPolicy(max_retries=3), sleep=_no_sleep)

    assert operation.calls == 4  # first attempt + 3 retries


async def test_non_retryable_error_is_raised_without_retrying() -> None:
    operation = _Flaky(100, InsufficientStockError(1, 5, 2))

    with pytest.raises(InsufficientStockError):
        await retry_async(operation, RetryPolicy(), sleep=_no_sleep)

    assert operation.calls == 1


async def test_waits_use_full_jitter_within_the_exponential_ceiling() -> None:
    waits: list[float] = []
    uppers: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    def fake_uniform(low: float, high: float) -> float:
        uppers.append(high)
        return high / 2

    operation = _Flaky(3, OptimisticConflictError(1))
    policy = RetryPolicy(base_delay_ms=10, max_delay_ms=1000)

    await retry_async(operation, policy, sleep=record_sleep, uniform=fake_uniform)

    assert uppers == [10, 20, 40]
    assert waits == [0.005, 0.010, 0.020]


async def test_each_retry_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    operation = _Flaky(2, OptimisticConflictError(9))

    with caplog.at_level(logging.INFO, logger="app.db.retry"):
        await retry_async(operation, RetryPolicy(), sleep=_no_sleep)

    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "retry 1/20" in messages[0]
    assert "OptimisticConflictError" in messages[0]


def test_sqlstate_is_read_from_both_driver_attribute_names() -> None:
    class _Psycopg(Exception):
        pgcode = "40001"

    assert is_retryable(DBAPIError("stmt", {}, _Psycopg()))
