"""Both strategies must honor the same contract; only their concurrency behavior differs."""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.stock.optimistic as optimistic_module
from app.config import LockStrategy
from app.domain.enums import MovementReason, OrderStatus
from app.domain.errors import (
    InsufficientStockError,
    OptimisticConflictError,
    ProductNotFoundError,
    StockLimitExceededError,
)
from app.domain.limits import MAX_INT32
from app.domain.models import Order, OrderItem, Product, StockMovement
from app.services.products import create_product
from app.stock import build_reserver
from app.stock.atomic import AtomicStockReserver
from app.stock.optimistic import OptimisticStockReserver

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]


async def _setup(session: AsyncSession, *quantities: int) -> tuple[int, list[int]]:
    """Create products with the given stock and a PENDING order id to attach movements to."""
    ids: list[int] = []
    for n, quantity in enumerate(quantities):
        product = await create_product(
            session,
            sku=f"P{n}",
            name=f"P{n}",
            price=Decimal("1.00"),
            initial_quantity=quantity,
        )
        ids.append(product.id)
    order = Order(status=OrderStatus.PENDING)
    session.add(order)
    await session.commit()
    return order.id, ids


def _items(order_id: int, wanted: dict[int, int]) -> list[OrderItem]:
    return [
        OrderItem(order_id=order_id, product_id=pid, quantity=q, unit_price=Decimal("1.00"))
        for pid, q in sorted(wanted.items())
    ]


async def _state(session: AsyncSession, product_id: int) -> tuple[int, int]:
    await session.rollback()
    row = (
        await session.execute(
            select(Product.available_quantity, Product.version).where(Product.id == product_id)
        )
    ).one()
    return row.available_quantity, row.version


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_reserve_debits_stock_bumps_version_and_records_movements(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    order_id, (a, b) = await _setup(session, 10, 5)
    reserver = build_reserver(strategy)

    async with session.begin():
        await reserver.reserve(session, order_id, _items(order_id, {a: 3, b: 5}))

    assert await _state(session, a) == (7, 1)
    assert await _state(session, b) == (0, 1)
    movements = (
        await session.scalars(
            select(StockMovement)
            .where(StockMovement.reason == MovementReason.ORDER)
            .order_by(StockMovement.product_id)
        )
    ).all()
    assert [(m.product_id, m.delta, m.order_id) for m in movements] == [
        (a, -3, order_id),
        (b, -5, order_id),
    ]


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_reserve_rejects_insufficient_stock_and_rolls_back_earlier_items(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    order_id, (a, b) = await _setup(session, 10, 1)
    reserver = build_reserver(strategy)

    with pytest.raises(InsufficientStockError) as raised:
        async with session.begin():
            await reserver.reserve(session, order_id, _items(order_id, {a: 2, b: 5}))

    assert raised.value.product_id == b
    assert (raised.value.requested, raised.value.available) == (5, 1)
    assert await _state(session, a) == (10, 0)  # first item undone with the transaction
    assert await _state(session, b) == (1, 0)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_release_restores_stock_and_records_cancellation(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    order_id, (a, b) = await _setup(session, 10, 5)
    reserver = build_reserver(strategy)
    items = _items(order_id, {a: 4, b: 2})
    async with session.begin():
        await reserver.reserve(session, order_id, items)

    async with session.begin():
        await reserver.release(session, order_id, items)

    assert await _state(session, a) == (10, 2)
    assert await _state(session, b) == (5, 2)
    movements = (
        await session.scalars(
            select(StockMovement)
            .where(StockMovement.reason == MovementReason.CANCELLATION)
            .order_by(StockMovement.product_id)
        )
    ).all()
    assert [(m.product_id, m.delta) for m in movements] == [(a, 4), (b, 2)]


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_restock_adds_stock_bumps_version_and_records_movement(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    _, (a,) = await _setup(session, 3)

    async with session.begin():
        await build_reserver(strategy).restock(session, a, 7)

    assert await _state(session, a) == (10, 1)
    movement = (
        await session.scalars(
            select(StockMovement).where(StockMovement.reason == MovementReason.RESTOCK)
        )
    ).one()
    assert (movement.product_id, movement.delta, movement.order_id) == (a, 7, None)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_restock_of_unknown_product_raises(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    with pytest.raises(ProductNotFoundError):
        async with session.begin():
            await build_reserver(strategy).restock(session, 999, 5)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_restock_that_would_overflow_the_integer_column_is_refused(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    _, (a,) = await _setup(session, MAX_INT32 - 2)

    with pytest.raises(StockLimitExceededError) as raised:
        async with session.begin():
            await build_reserver(strategy).restock(session, a, 3)

    assert raised.value.product_id == a
    assert await _state(session, a) == (MAX_INT32 - 2, 0)  # nothing changed
    await session.rollback()  # end the read transaction _state left open
    async with session.begin():
        await build_reserver(strategy).restock(session, a, 2)  # exactly up to the limit is fine
    assert await _state(session, a) == (MAX_INT32, 1)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_release_that_would_overflow_the_integer_column_is_refused(
    session: AsyncSession, strategy: LockStrategy
) -> None:
    """A cancellation gives units back; if the product was restocked to the limit in the
    meantime, there is no room left. It must fail cleanly, not with a database error."""
    order_id, (a,) = await _setup(session, MAX_INT32 - 1)

    with pytest.raises(StockLimitExceededError):
        async with session.begin():
            await build_reserver(strategy).release(session, order_id, _items(order_id, {a: 5}))

    assert await _state(session, a) == (MAX_INT32 - 1, 0)


async def test_optimistic_detects_a_concurrent_change_as_conflict(
    session: AsyncSession,
    app_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deterministic version of the race: another transaction commits between our read
    and our UPDATE. We must get a conflict (retryable), not a lost update."""
    order_id, (a,) = await _setup(session, 10)
    original_read = optimistic_module._read  # pyright: ignore[reportPrivateUsage]
    raced = False

    async def read_then_let_a_competitor_win(s: AsyncSession, product_id: int):
        nonlocal raced
        snapshot = await original_read(s, product_id)
        if not raced:  # only after our first read
            raced = True
            async with app_sessionmaker() as other, other.begin():
                await OptimisticStockReserver().reserve(
                    other, order_id, _items(order_id, {product_id: 1})
                )
        return snapshot

    monkeypatch.setattr(optimistic_module, "_read", read_then_let_a_competitor_win)

    with pytest.raises(OptimisticConflictError) as raised:
        async with session.begin():
            await OptimisticStockReserver().reserve(session, order_id, _items(order_id, {a: 2}))

    assert raised.value.product_id == a
    assert await _state(session, a) == (9, 1)  # only the competitor's change survived


async def test_atomic_waits_for_a_concurrent_reservation_instead_of_conflicting(
    session: AsyncSession, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """Where the optimistic strategy gets a conflict and must retry, the atomic one just
    waits for the row lock and then succeeds on the first try: no version to lose."""
    order_id, (a,) = await _setup(session, 10)
    reserver = AtomicStockReserver()
    await session.rollback()

    async def competitor() -> None:
        async with app_sessionmaker() as other, other.begin():
            await reserver.reserve(other, order_id, _items(order_id, {a: 3}))

    async with session.begin():
        await reserver.reserve(session, order_id, _items(order_id, {a: 2}))  # holds the row lock
        task = asyncio.create_task(competitor())
        await asyncio.sleep(0.3)
        assert not task.done()  # it is waiting for us, not failing
    await asyncio.wait_for(task, 10)  # our commit released the lock

    assert await _state(session, a) == (5, 2)  # both debits applied, nothing lost
