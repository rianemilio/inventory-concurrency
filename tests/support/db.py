"""Database helpers shared by integration and concurrency tests."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.domain.enums import MovementReason, OrderStatus
from app.domain.errors import OrderFailedError
from app.domain.models import IdempotencyKey, Order, OrderItem, Product, StockMovement
from app.services.orders import OrderDetails, OrderLine, OrderService
from app.services.products import create_product


async def truncate_all(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE restock_idempotency_keys, idempotency_keys, stock_movements, "
                "order_items, orders, products RESTART IDENTITY CASCADE"
            )
        )


async def seed_product(sessionmaker: async_sessionmaker[AsyncSession], sku: str, stock: int) -> int:
    async with sessionmaker() as session:
        product = await create_product(
            session, sku=sku, name=sku, price=Decimal("10.00"), initial_quantity=stock
        )
        return product.id


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the database says after a burst of orders."""

    confirmed: int
    failed: int
    pending: int
    stock: int
    ledger: int  # SUM(delta) of the product's movements: must equal `stock`
    order_movements: int


async def outcome(sessionmaker: async_sessionmaker[AsyncSession], product_id: int) -> Outcome:
    async with sessionmaker() as session:
        by_status = await session.execute(select(Order.status, func.count()).group_by(Order.status))
        counts = {row[0]: row[1] for row in by_status}
        stock = await session.scalar(
            select(Product.available_quantity).where(Product.id == product_id)
        )
        ledger = await session.scalar(
            select(func.coalesce(func.sum(StockMovement.delta), 0)).where(
                StockMovement.product_id == product_id
            )
        )
        order_movements = await session.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(
                StockMovement.product_id == product_id,
                StockMovement.reason == MovementReason.ORDER,
            )
        )
    return Outcome(
        confirmed=counts.get(OrderStatus.CONFIRMED, 0),
        failed=counts.get(OrderStatus.FAILED, 0),
        pending=counts.get(OrderStatus.PENDING, 0),
        stock=stock or 0,
        ledger=int(ledger or 0),
        order_movements=order_movements or 0,
    )


type PlaceResult = OrderDetails | BaseException


async def place_concurrently(
    service: OrderService, orders: Sequence[Sequence[OrderLine]], time_limit: float = 60
) -> list[PlaceResult]:
    """Fire all orders at once. The time limit turns a deadlock into a failure, not a hang."""
    async with asyncio.timeout(time_limit):
        return await asyncio.gather(
            *(service.place_order(lines) for lines in orders), return_exceptions=True
        )


def failures(results: Sequence[object]) -> list[OrderFailedError]:
    """The OrderFailedError results; any other exception is re-raised so it fails the test."""
    found: list[OrderFailedError] = []
    for result in results:
        if isinstance(result, OrderFailedError):
            found.append(result)
        elif isinstance(result, BaseException):
            raise result
    return found


async def insert_order(
    sessionmaker: async_sessionmaker[AsyncSession],
    lines: Sequence[tuple[int, int]],
    status: OrderStatus = OrderStatus.PENDING,
    *,
    age: timedelta | None = None,
    idempotency: tuple[str, str] | None = None,
) -> int:
    """Insert an order (default PENDING) without touching stock, as Tx1 would.

    Lets tests hold an order in a state the public API passes through too quickly to catch.
    `age` backdates created_at, to simulate an order that has been there for a while.
    `idempotency` is a (key, request_hash) pair to bind to the order, as Tx1 would."""
    async with sessionmaker() as session, session.begin():
        order = Order(status=status)
        if age is not None:
            order.created_at = datetime.now(UTC) - age
        session.add(order)
        await session.flush()
        if idempotency is not None:
            session.add(
                IdempotencyKey(key=idempotency[0], request_hash=idempotency[1], order_id=order.id)
            )
        session.add_all(
            OrderItem(
                order_id=order.id,
                product_id=product_id,
                quantity=quantity,
                unit_price=Decimal("10"),
            )
            for product_id, quantity in lines
        )
        return order.id


@dataclass(frozen=True, slots=True)
class StockReport:
    stock: int  # products.available_quantity
    ledger: int  # SUM of every movement's delta
    expected: int  # incoming stock minus the quantity of CONFIRMED orders, from other tables


async def stock_report(
    sessionmaker: async_sessionmaker[AsyncSession], product_id: int
) -> StockReport:
    """Three independent ways to arrive at the same number. If they ever disagree, a
    concurrent path lost or duplicated an update."""
    async with sessionmaker() as session:
        stock = await session.scalar(
            select(Product.available_quantity).where(Product.id == product_id)
        )
        ledger = await session.scalar(
            select(func.coalesce(func.sum(StockMovement.delta), 0)).where(
                StockMovement.product_id == product_id
            )
        )
        incoming = await session.scalar(
            select(func.coalesce(func.sum(StockMovement.delta), 0)).where(
                StockMovement.product_id == product_id,
                StockMovement.reason.in_([MovementReason.INITIAL, MovementReason.RESTOCK]),
            )
        )
        sold = await session.scalar(
            select(func.coalesce(func.sum(OrderItem.quantity), 0))
            .join(Order, Order.id == OrderItem.order_id)
            .where(OrderItem.product_id == product_id, Order.status == OrderStatus.CONFIRMED)
        )
    return StockReport(stock or 0, int(ledger or 0), int(incoming or 0) - int(sold or 0))
