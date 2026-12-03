"""Re-run a whole transaction when it lost a race, instead of failing the request.

Retrying only makes sense for *transient* conflicts, where running the same work again
can succeed. Business failures (e.g. not enough stock) must never be retried.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.exc import DBAPIError

from app.domain.errors import OptimisticConflictError

logger = logging.getLogger(__name__)

# PostgreSQL SQLSTATEs: 40001 = serialization_failure, 40P01 = deadlock_detected.
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_retries: int = 20  # extra attempts after the first one
    base_delay_ms: float = 5.0
    max_delay_ms: float = 250.0

    def ceiling_ms(self, retry_number: int) -> float:
        """Upper bound of the wait before retry N (1-based): base * 2^(N-1), capped."""
        return min(self.max_delay_ms, self.base_delay_ms * 2 ** (retry_number - 1))


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, OptimisticConflictError):
        return True
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        return sqlstate in RETRYABLE_SQLSTATES
    return False


async def retry_async[T](
    operation: Callable[[], Awaitable[T]],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    uniform: Callable[[float, float], float] = random.uniform,
) -> T:
    """Run `operation` (a complete transaction), retrying on transient conflicts.

    Full jitter: the wait is a random value in [0, ceiling]. Without the randomness,
    all losers of a race would wake up together and collide again."""
    retries = 0
    while True:
        try:
            return await operation()
        except Exception as exc:
            if not is_retryable(exc) or retries >= policy.max_retries:
                raise
            retries += 1
            logger.info(
                "retrying transaction (retry %d/%d) after %s: %s",
                retries,
                policy.max_retries,
                type(exc).__name__,
                exc,
            )
            await sleep(uniform(0, policy.ceiling_ms(retries)) / 1000)
