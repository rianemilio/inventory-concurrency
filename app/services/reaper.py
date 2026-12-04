"""Recovery of orders that were left PENDING.

Tx1 commits the order as PENDING before Tx2 starts. If the process dies in between (or the
database goes away right when Tx3 should record a failure), the order stays PENDING forever.
The reaper expires such orders: it marks them FAILED with an explanatory reason.

No stock has to be given back: stock is only taken inside Tx2, in the same transaction that
confirms the order, so a PENDING order never reserved anything.
"""

import asyncio
import contextlib
import logging
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import OrderStatus
from app.domain.models import IdempotencyKey, Order, RestockKey
from app.logging import bind_order

logger = logging.getLogger(__name__)

BATCH_SIZE = 100


def expired_reason(older_than: timedelta) -> str:
    seconds = older_than.total_seconds()
    return f"Expired: still PENDING after {seconds:.0f} s, processing was interrupted"


async def expire_stuck_orders(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    older_than: timedelta,
    batch_size: int = BATCH_SIZE,
) -> list[int]:
    """Expire up to `batch_size` PENDING orders older than `older_than`; return their ids.

    FOR UPDATE SKIP LOCKED does two jobs at once. An order that a Tx2 (or a cancellation) is
    working on holds its row lock, so it is skipped and never expired under that transaction's
    feet. And two reapers running at the same time (several workers) never pick the same
    order: each takes a different batch instead of waiting for the other.

    Age is measured with the database clock, so it does not depend on the app servers' clocks.
    """
    async with sessionmaker() as session, session.begin():
        ids = list(
            await session.scalars(
                select(Order.id)
                .where(
                    Order.status == OrderStatus.PENDING,
                    Order.created_at < func.now() - older_than,
                )
                .order_by(Order.id)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        if ids:
            await session.execute(
                update(Order)
                .where(Order.id.in_(ids))
                .values(status=OrderStatus.FAILED, failure_reason=expired_reason(older_than))
            )
    for order_id in ids:
        with bind_order(order_id):
            logger.warning("order expired", extra={"pending_for_s": older_than.total_seconds()})
    return ids


async def purge_idempotency_keys(
    sessionmaker: async_sessionmaker[AsyncSession], *, older_than: timedelta
) -> int:
    """Forget the idempotency keys (of orders and of restocks) older than `older_than`; return
    how many. A key outlives its order by design, so that a late retry still gets the answer;
    after the TTL it is assumed nobody will retry any more."""
    purged = 0
    async with sessionmaker() as session, session.begin():
        for key_table in (IdempotencyKey, RestockKey):
            deleted = await session.scalars(
                delete(key_table)
                .where(key_table.created_at < func.now() - older_than)
                .returning(key_table.key)
            )
            purged += len(deleted.all())
    return purged


async def run_reaper(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    interval: float,
    pending_timeout: timedelta,
    stop: asyncio.Event,
    key_ttl: timedelta = timedelta(hours=24),
) -> None:
    """Expire stuck orders every `interval` seconds until `stop` is set.

    A failed pass (database briefly unreachable) is logged and the loop carries on: a
    background task that dies silently is worse than one that retries. Setting `stop` wakes
    it at once instead of waiting out the interval, so shutdown is immediate."""
    logger.info(
        "reaper started",
        extra={"interval_s": interval, "pending_timeout_s": pending_timeout.total_seconds()},
    )
    while not stop.is_set():
        try:
            # More than one batch may be waiting (for instance after an outage): drain them.
            while not stop.is_set():
                expired = await expire_stuck_orders(sessionmaker, older_than=pending_timeout)
                if len(expired) < BATCH_SIZE:
                    break
            purged = await purge_idempotency_keys(sessionmaker, older_than=key_ttl)
            if purged:
                logger.info("purged idempotency keys", extra={"count": purged})
        except Exception:
            logger.exception("reaper pass failed")
        with contextlib.suppress(TimeoutError):  # the interval elapsed: run another pass
            await asyncio.wait_for(stop.wait(), timeout=interval)
    logger.info("reaper stopped")
