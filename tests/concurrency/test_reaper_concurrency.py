"""The reaper racing with real work: other reapers, and the Tx2 of the very order it expires."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy
from app.db.retry import RetryPolicy
from app.domain.enums import OrderStatus
from app.domain.errors import OrderNotPendingError
from app.domain.models import Order
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderService
from app.services.reaper import expire_stuck_orders
from app.stock import build_reserver
from tests.support.db import insert_order, seed_product, stock_report

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]


async def _drain(sessionmaker: async_sessionmaker[AsyncSession], batch_size: int) -> list[int]:
    expired: list[int] = []
    while batch := await expire_stuck_orders(
        sessionmaker, older_than=timedelta(minutes=5), batch_size=batch_size
    ):
        expired += batch
    return expired


async def test_two_reapers_at_once_never_expire_the_same_order(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    product = await seed_product(sessionmaker, "A", stock=10)
    orders = [
        await insert_order(sessionmaker, [(product, 1)], age=timedelta(minutes=10))
        for _ in range(60)
    ]

    first, second = await asyncio.wait_for(
        asyncio.gather(_drain(sessionmaker, 7), _drain(sessionmaker, 7)), 30
    )

    assert not set(first) & set(second)  # SKIP LOCKED: each order went to one reaper only
    assert sorted(first + second) == sorted(orders)  # and none was missed
    async with sessionmaker() as session:
        failed = await session.scalar(
            select(func.count()).select_from(Order).where(Order.status == OrderStatus.FAILED)
        )
    assert failed == 60


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_expiry_racing_the_confirmation_of_the_same_order(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """Both outcomes are valid: the confirmation wins (stock taken, order CONFIRMED) or the
    reaper wins (order FAILED, the confirmation aborts and takes nothing). What is not valid is
    an expired order that kept the stock, or a confirmed order the reaper also expired."""
    service = OrderService(
        sessionmaker,
        FakePaymentGateway(),
        build_reserver(strategy),
        RetryPolicy(max_retries=20, base_delay_ms=5),
    )
    products = [await seed_product(sessionmaker, f"P{n}", stock=10) for n in range(20)]
    pending = [await insert_order(sessionmaker, [(p, 3)]) for p in products]

    confirmations = [service._confirm(order_id) for order_id in pending]  # pyright: ignore[reportPrivateUsage]
    reaper = expire_stuck_orders(sessionmaker, older_than=timedelta(0))
    async with asyncio.timeout(30):
        *results, _ = await asyncio.gather(*confirmations, reaper, return_exceptions=True)

    for result in results:  # the only acceptable failure: it found the order already expired
        assert result is None or isinstance(result, OrderNotPendingError)
    for order_id, product, result in zip(pending, products, results, strict=True):
        async with sessionmaker() as session:
            order = await session.get(Order, order_id)
        assert order is not None
        report = await stock_report(sessionmaker, product)
        if order.status == OrderStatus.CONFIRMED:
            assert result is None
            assert report.stock == report.ledger == report.expected == 7  # taken once
        else:
            assert order.status == OrderStatus.FAILED
            assert isinstance(result, OrderNotPendingError)
            assert report.stock == report.ledger == report.expected == 10  # nothing taken
