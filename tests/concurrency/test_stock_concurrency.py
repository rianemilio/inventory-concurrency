"""Real concurrency against PostgreSQL, at the service layer.

Every task gets its own session (OrderService opens one per transaction), and the pool is
large enough that all orders really run at the same time.
"""

import logging

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy
from app.db.retry import RetryPolicy
from app.demo.naive import NaiveStockReserver
from app.domain.errors import OrderFailedError
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderLine, OrderService
from app.stock import build_reserver
from app.stock.base import StockReserver
from tests.support.db import failures, outcome, place_concurrently, seed_product

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]
RETRY_LOGGER = "app.db.retry"


def _service(
    sessionmaker: async_sessionmaker[AsyncSession], reserver: StockReserver
) -> OrderService:
    return OrderService(
        sessionmaker, FakePaymentGateway(), reserver, RetryPolicy(max_retries=20, base_delay_ms=5)
    )


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_100_orders_for_10_units_sell_exactly_10(
    sessionmaker: async_sessionmaker[AsyncSession],
    strategy: LockStrategy,
    caplog: pytest.LogCaptureFixture,
) -> None:
    product = await seed_product(sessionmaker, "HOT", stock=10)
    service = _service(sessionmaker, build_reserver(strategy))

    with caplog.at_level(logging.INFO, logger=RETRY_LOGGER):
        results = await place_concurrently(service, [[OrderLine(product, 1)]] * 100)

    rejected = failures(results)  # raises if anything failed in an unexpected way
    result = await outcome(sessionmaker, product)
    assert result.confirmed == 10
    assert result.failed == 90
    assert result.pending == 0  # nothing left half-done
    assert (result.stock, result.ledger, result.order_movements) == (0, 0, 10)
    # The 90 losers failed for the right reason: no stock, not "too much contention".
    assert len(rejected) == 90
    assert all(e.product_id == product for e in rejected)
    assert all("Insufficient stock" in e.reason for e in rejected)
    retries = [r for r in caplog.records if r.name == RETRY_LOGGER]
    if strategy == "optimistic":
        assert retries  # the version check really fired and was absorbed by retries
    else:
        assert retries == []  # pessimistic and atomic just queue on the row: no conflicts


async def test_naive_read_then_write_oversells(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """The control experiment: without lock or version, the same test sells too much."""
    product = await seed_product(sessionmaker, "HOT", stock=10)
    service = _service(sessionmaker, NaiveStockReserver(pause=0.05))

    results = await place_concurrently(service, [[OrderLine(product, 1)]] * 100)

    failures(results)
    result = await outcome(sessionmaker, product)
    assert result.confirmed > 10  # more orders confirmed than there were units
    assert result.ledger != result.stock  # and the ledger no longer explains the stock


@pytest.mark.parametrize(
    ("strategy", "pairs"),
    [
        ("pessimistic", 50),
        # The optimistic strategy takes no product locks, so it cannot deadlock. Its cost is
        # retries: with plenty of stock every order eventually succeeds, so one order can lose
        # a race against every other order. 2 x 10 = 20 orders means at most 19 conflicts per
        # order, below the 20-retry limit; 100 orders would legitimately exhaust it (see the
        # benchmark and the README limitations).
        ("optimistic", 10),
        # Atomic updates rows in ascending id order too, so it queues like the pessimistic one.
        ("atomic", 50),
    ],
)
async def test_crossed_product_order_does_not_deadlock(
    sessionmaker: async_sessionmaker[AsyncSession],
    strategy: LockStrategy,
    pairs: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Orders (A, B) and (B, A) at once: with naive lock order this is a textbook deadlock.
    Items are always locked by ascending product id, so they just queue."""
    a = await seed_product(sessionmaker, "A", stock=1000)
    b = await seed_product(sessionmaker, "B", stock=1000)
    service = _service(sessionmaker, build_reserver(strategy))
    orders = [[OrderLine(a, 1), OrderLine(b, 1)], [OrderLine(b, 1), OrderLine(a, 1)]] * pairs
    total = len(orders)

    with caplog.at_level(logging.INFO, logger=RETRY_LOGGER):
        results = await place_concurrently(service, orders, time_limit=30)

    assert not failures(results)
    assert all(not isinstance(r, BaseException) for r in results)
    for product in (a, b):
        result = await outcome(sessionmaker, product)
        assert (result.stock, result.ledger, result.order_movements) == (
            1000 - total,
            1000 - total,
            total,
        )
    if strategy != "optimistic":
        assert not [r for r in caplog.records if r.name == RETRY_LOGGER]  # no deadlock, no retry


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_multi_item_orders_roll_back_cleanly_under_contention(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """Plenty of A but only 10 B: each order takes 2 A then 1 B. The 20 orders that lose on
    B must give back the A they had reserved in the same transaction."""
    a = await seed_product(sessionmaker, "A", stock=100)
    b = await seed_product(sessionmaker, "B", stock=10)
    service = _service(sessionmaker, build_reserver(strategy))

    results = await place_concurrently(service, [[OrderLine(a, 2), OrderLine(b, 1)]] * 30)

    rejected = failures(results)
    result_a, result_b = await outcome(sessionmaker, a), await outcome(sessionmaker, b)
    assert result_a.confirmed == 10  # same orders touch both products
    assert (result_a.stock, result_a.ledger) == (80, 80)  # 10 orders x 2, nothing leaked
    assert (result_b.stock, result_b.ledger) == (0, 0)
    assert len(rejected) == 20
    assert all(isinstance(e, OrderFailedError) and e.product_id == b for e in rejected)


@pytest.mark.parametrize("strategy", ["pessimistic", "atomic"])
async def test_every_order_is_confirmed_when_stock_is_plentiful(
    sessionmaker: async_sessionmaker[AsyncSession],
    strategy: LockStrategy,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """150 orders for 150 units on one row: the hardest case for the optimistic strategy,
    which loses about three quarters of them to contention with the default 20 retries
    (see the README). The atomic strategy has no version to lose a race on, so it
    confirms all of them without a single retry, as the pessimistic one does."""
    product = await seed_product(sessionmaker, "HOT", stock=150)
    service = _service(sessionmaker, build_reserver(strategy))

    with caplog.at_level(logging.INFO, logger=RETRY_LOGGER):
        results = await place_concurrently(service, [[OrderLine(product, 1)]] * 150)

    assert not failures(results)
    result = await outcome(sessionmaker, product)
    assert (result.confirmed, result.failed, result.pending) == (150, 0, 0)
    assert (result.stock, result.ledger, result.order_movements) == (0, 0, 150)
    assert [r for r in caplog.records if r.name == RETRY_LOGGER] == []
