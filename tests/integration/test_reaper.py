from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import OrderStatus
from app.domain.errors import OrderNotPendingError
from app.domain.models import Order, Product, StockMovement
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderService
from app.services.reaper import expire_stuck_orders
from app.stock import build_reserver
from tests.support.db import insert_order, seed_product

TIMEOUT = timedelta(minutes=5)


async def _status(sessionmaker: async_sessionmaker[AsyncSession], order_id: int) -> OrderStatus:
    async with sessionmaker() as session:
        order = await session.get(Order, order_id)
        assert order is not None
        return order.status


async def test_old_pending_orders_are_expired_and_recent_ones_are_left_alone(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    product = await seed_product(app_sessionmaker, "A", stock=10)
    stuck = await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=10))
    recent = await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=1))

    expired = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT)

    assert expired == [stuck]
    assert await _status(app_sessionmaker, stuck) == OrderStatus.FAILED
    assert await _status(app_sessionmaker, recent) == OrderStatus.PENDING


async def test_the_expired_order_says_why(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    product = await seed_product(app_sessionmaker, "A", stock=10)
    order_id = await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=10))

    await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT)

    async with app_sessionmaker() as session:
        order = await session.get(Order, order_id)
    assert order is not None
    assert order.failure_reason is not None
    assert order.failure_reason.startswith("Expired: still PENDING after 300 s")


async def test_expiring_an_order_does_not_touch_stock(
    app_sessionmaker: async_sessionmaker[AsyncSession], session: AsyncSession
) -> None:
    """A PENDING order never reserved anything, so there is nothing to give back."""
    product = await seed_product(app_sessionmaker, "A", stock=10)
    await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=10))

    await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT)

    await session.rollback()
    movements = await session.scalar(select(func.count()).select_from(StockMovement))
    assert movements == 1  # only the INITIAL one
    assert await session.scalar(select(Product.available_quantity)) == 10


@pytest.mark.parametrize(
    "status", [OrderStatus.CONFIRMED, OrderStatus.CANCELLED, OrderStatus.FAILED]
)
async def test_orders_that_are_not_pending_are_never_touched(
    app_sessionmaker: async_sessionmaker[AsyncSession], status: OrderStatus
) -> None:
    product = await seed_product(app_sessionmaker, "A", stock=10)
    order_id = await insert_order(app_sessionmaker, [(product, 3)], status, age=timedelta(days=30))

    assert await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT) == []
    assert await _status(app_sessionmaker, order_id) == status


async def test_an_order_locked_by_a_running_transaction_is_skipped(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """A Tx2 holds the order's row lock while it works. The reaper must neither wait for it
    nor expire the order under it: it skips the row, and gets it on a later pass."""
    product = await seed_product(app_sessionmaker, "A", stock=10)
    order_id = await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=10))

    async with app_sessionmaker() as holder, holder.begin():
        await holder.scalar(select(Order).where(Order.id == order_id).with_for_update())

        skipped = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT)  # no waiting

    assert skipped == []
    assert await _status(app_sessionmaker, order_id) == OrderStatus.PENDING
    assert await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT) == [order_id]


async def test_each_pass_handles_at_most_one_batch(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    product = await seed_product(app_sessionmaker, "A", stock=10)
    ids = [
        await insert_order(app_sessionmaker, [(product, 1)], age=timedelta(minutes=10))
        for _ in range(5)
    ]

    first = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT, batch_size=2)
    second = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT, batch_size=2)
    third = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT, batch_size=2)
    fourth = await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT, batch_size=2)

    assert first == ids[:2]
    assert second == ids[2:4]
    assert third == ids[4:]
    assert fourth == []


async def test_a_confirmation_that_arrives_after_the_expiry_aborts_cleanly(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """The slow Tx2 of an order that was already expired must not confirm it (nor take stock)."""
    product = await seed_product(app_sessionmaker, "A", stock=10)
    order_id = await insert_order(app_sessionmaker, [(product, 3)], age=timedelta(minutes=10))
    await expire_stuck_orders(app_sessionmaker, older_than=TIMEOUT)
    service = OrderService(app_sessionmaker, FakePaymentGateway(), build_reserver("pessimistic"))

    with pytest.raises(OrderNotPendingError):
        await service._confirm(order_id)  # pyright: ignore[reportPrivateUsage]

    assert await _status(app_sessionmaker, order_id) == OrderStatus.FAILED
