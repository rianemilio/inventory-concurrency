"""Fire a burst of concurrent orders at one strategy and report what the database says.

Used by the demo page and by scripts/bench.py. Each run creates a throwaway product, so
runs never interfere with each other, and deletes everything it created at the end.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.retry import RetryPolicy
from app.db.session import build_engine, build_sessionmaker
from app.demo.naive import NaiveStockReserver
from app.domain.enums import MovementReason, OrderStatus
from app.domain.errors import OrderFailedError
from app.domain.models import Order, OrderItem, Product, StockMovement
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderLine, OrderService
from app.services.products import create_product
from app.stock import StockReserver, build_reserver

type DemoStrategy = Literal["pessimistic", "optimistic", "atomic", "naive"]

RETRY_LOGGER = "app.db.retry"


@dataclass(frozen=True, slots=True)
class DemoResult:
    strategy: DemoStrategy
    stock: int  # units available before the burst
    orders: int  # simultaneous orders of one unit each
    seconds: float
    confirmed: int
    no_stock: int  # failed because the stock ran out (the expected, correct failure)
    contention: int  # failed because the retries ran out (optimistic only)
    errors: int  # anything else: should always be 0
    retries: int
    final_stock: int  # products.available_quantity after the burst
    ledger: int  # SUM(delta) of the product's movements
    expected: int  # incoming stock minus units of CONFIRMED orders (from order_items)

    @property
    def invariant_ok(self) -> bool:
        """The three independent ways of computing the stock agree."""
        return self.final_stock == self.ledger == self.expected

    @property
    def oversold(self) -> bool:
        """More orders were confirmed than there were units: the bug."""
        return self.confirmed > self.stock


class _RetryCounter(logging.Handler):
    """Counts retries without instrumenting the code under test: it listens to its log."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1


def _reserver_for(strategy: DemoStrategy) -> StockReserver:
    if strategy == "naive":
        return NaiveStockReserver()
    return build_reserver(strategy)


async def run_demo(
    settings: Settings, strategy: DemoStrategy, *, stock: int, orders: int
) -> DemoResult:
    # A dedicated pool with one connection per order: with the app's small pool the
    # "simultaneous" orders would just queue for a connection and never race.
    engine = build_engine(
        settings.model_copy(update={"db_pool_size": orders + 10, "db_max_overflow": 0})
    )
    try:
        return await _run(build_sessionmaker(engine), settings, strategy, stock, orders)
    finally:
        await engine.dispose()


async def _run(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    strategy: DemoStrategy,
    stock: int,
    orders: int,
) -> DemoResult:
    async with sessionmaker() as session:
        product = await create_product(
            session,
            sku=f"demo-{uuid.uuid4().hex[:12]}",
            name="Demo product",
            price=Decimal("10.00"),
            initial_quantity=stock,
        )
    service = OrderService(
        sessionmaker,
        FakePaymentGateway(),
        _reserver_for(strategy),
        RetryPolicy(max_retries=settings.max_retries, base_delay_ms=settings.retry_base_delay_ms),
    )

    counter = _RetryCounter()
    retry_logger = logging.getLogger(RETRY_LOGGER)
    previous_level = retry_logger.level
    retry_logger.addHandler(counter)
    retry_logger.setLevel(logging.INFO)  # retries are INFO; make sure they are emitted
    try:
        started = time.perf_counter()
        results = await asyncio.gather(
            *(service.place_order([OrderLine(product.id, 1)]) for _ in range(orders)),
            return_exceptions=True,
        )
        seconds = time.perf_counter() - started
    finally:
        retry_logger.removeHandler(counter)
        retry_logger.setLevel(previous_level)

    confirmed = no_stock = contention = errors = 0
    for result in results:
        if isinstance(result, OrderFailedError):
            if "Insufficient stock" in result.reason:
                no_stock += 1
            else:
                contention += 1
        elif isinstance(result, BaseException):
            errors += 1
        else:
            confirmed += 1

    try:
        final_stock, ledger, expected = await _report(sessionmaker, product.id)
    finally:
        await _delete_demo_data(sessionmaker, product.id)
    return DemoResult(
        strategy=strategy,
        stock=stock,
        orders=orders,
        seconds=seconds,
        confirmed=confirmed,
        no_stock=no_stock,
        contention=contention,
        errors=errors,
        retries=counter.count,
        final_stock=final_stock,
        ledger=ledger,
        expected=expected,
    )


async def _report(
    sessionmaker: async_sessionmaker[AsyncSession], product_id: int
) -> tuple[int, int, int]:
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
    return stock or 0, int(ledger or 0), int(incoming or 0) - int(sold or 0)


async def _delete_demo_data(
    sessionmaker: async_sessionmaker[AsyncSession], product_id: int
) -> None:
    """Remove exactly what this run created: its product, and the orders that only
    contain that product."""
    async with sessionmaker() as session, session.begin():
        order_ids = (
            await session.scalars(
                select(OrderItem.order_id).where(OrderItem.product_id == product_id)
            )
        ).all()
        await session.execute(delete(StockMovement).where(StockMovement.product_id == product_id))
        await session.execute(delete(OrderItem).where(OrderItem.product_id == product_id))
        await session.execute(delete(Order).where(Order.id.in_(order_ids)))
        await session.execute(delete(Product).where(Product.id == product_id))
