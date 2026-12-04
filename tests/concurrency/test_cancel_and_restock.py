"""Cancellation and restock racing with orders, on both lock strategies."""

import asyncio
from collections.abc import Awaitable

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy
from app.db.retry import RetryPolicy, retry_async
from app.domain.enums import OrderStatus
from app.domain.errors import OrderNotPendingError
from app.domain.models import Order
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderDetails, OrderLine, OrderService
from app.services.stock import StockService
from app.stock import build_reserver
from tests.support.db import (
    failures,
    insert_order,
    outcome,
    place_concurrently,
    seed_product,
    stock_report,
)

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]
POLICY = RetryPolicy(max_retries=20, base_delay_ms=5)


def _services(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> tuple[OrderService, StockService]:
    reserver = build_reserver(strategy)
    orders = OrderService(sessionmaker, FakePaymentGateway(), reserver, POLICY)
    return orders, StockService(sessionmaker, reserver, POLICY)


async def _count_by_status(
    sessionmaker: async_sessionmaker[AsyncSession], status: OrderStatus
) -> int:
    async with sessionmaker() as session:
        return (
            await session.scalar(
                select(func.count()).select_from(Order).where(Order.status == status)
            )
            or 0
        )


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_cancel_racing_the_confirmation_of_the_same_order(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """Both outcomes are valid: cancel wins (confirmation aborts, stock never moved) or the
    confirmation wins (cancel then returns the stock). What is not valid is a cancelled
    order that keeps the stock, or stock returned for an order that was never confirmed."""
    orders, _ = _services(sessionmaker, strategy)
    products = [await seed_product(sessionmaker, f"P{n}", stock=10) for n in range(20)]
    pending = [await insert_order(sessionmaker, [(p, 3)]) for p in products]

    def confirm(order_id: int) -> Awaitable[object]:
        return retry_async(lambda: orders._confirm(order_id), POLICY)  # pyright: ignore[reportPrivateUsage]

    calls: list[Awaitable[object]] = []
    for order_id in pending:
        calls += [confirm(order_id), orders.cancel_order(order_id)]
    async with asyncio.timeout(60):
        results = await asyncio.gather(*calls, return_exceptions=True)

    for result in results:
        # The only acceptable failure: a confirmation that found the order already cancelled.
        assert not isinstance(result, BaseException) or isinstance(result, OrderNotPendingError)
    assert await _count_by_status(sessionmaker, OrderStatus.CANCELLED) == 20
    for product in products:
        report = await stock_report(sessionmaker, product)
        assert report.stock == report.ledger == report.expected == 10  # back to the start


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_restock_racing_orders_keeps_the_ledger_exact(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    orders, stock = _services(sessionmaker, strategy)
    product = await seed_product(sessionmaker, "HOT", stock=0)

    calls: list[Awaitable[object]] = [
        orders.place_order([OrderLine(product, 1)]) for _ in range(50)
    ]
    calls += [stock.restock(product, 1) for _ in range(50)]
    async with asyncio.timeout(60):
        results = await asyncio.gather(*calls, return_exceptions=True)

    # Orders that arrived before enough stock existed fail with a clear business error
    # (or, for the optimistic strategy, by contention); nothing else may go wrong.
    failures(results[:50])
    assert not [r for r in results[50:] if isinstance(r, BaseException)]  # every restock landed
    result = await outcome(sessionmaker, product)
    report = await stock_report(sessionmaker, product)
    assert result.pending == 0
    assert report.stock == report.ledger == report.expected
    assert report.stock == 50 - result.confirmed  # 50 units came in, one left per sale


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_invariant_holds_after_a_mixed_battery(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """Orders, cancellations and restocks all at once, over two products."""
    orders, stock = _services(sessionmaker, strategy)
    a = await seed_product(sessionmaker, "A", stock=20)
    b = await seed_product(sessionmaker, "B", stock=20)

    # Phase 1: a first wave of orders of different shapes.
    shapes = [[OrderLine(a, 1)], [OrderLine(b, 2)], [OrderLine(a, 1), OrderLine(b, 1)]]
    first_wave = await place_concurrently(orders, shapes * 10)
    failures(first_wave)
    confirmed_ids = [r.order.id for r in first_wave if isinstance(r, OrderDetails)]
    assert confirmed_ids  # the scenario is meaningless if nothing was sold

    # Phase 2: cancel some of them, restock both products and sell more, all at once.
    calls: list[Awaitable[object]] = [orders.cancel_order(i) for i in confirmed_ids[:8]]
    calls += [stock.restock(product, 5) for product in (a, b) for _ in range(3)]
    calls += [orders.place_order([OrderLine(a, 2)]) for _ in range(10)]
    calls += [orders.place_order([OrderLine(b, 1)]) for _ in range(10)]
    async with asyncio.timeout(60):
        results = await asyncio.gather(*calls, return_exceptions=True)

    failures(results)  # only OrderFailedError is an acceptable failure
    assert (await outcome(sessionmaker, a)).pending == 0
    for product in (a, b):
        report = await stock_report(sessionmaker, product)
        assert report.stock >= 0
        assert report.stock == report.ledger == report.expected
