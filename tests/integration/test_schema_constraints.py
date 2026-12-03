"""The database must reject invalid data on its own, even if application code is buggy.

These tests bypass the API on purpose: constraints are the last line of defense for the
concurrency invariants (e.g. stock can never go negative).
"""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason, OrderStatus
from app.domain.models import Order, OrderItem, Product, StockMovement


async def _product(session: AsyncSession, sku: str = "S1", quantity: int = 5) -> Product:
    product = Product(sku=sku, name="n", price=Decimal("1.00"), available_quantity=quantity)
    session.add(product)
    await session.flush()
    return product


async def test_negative_stock_is_rejected(session: AsyncSession) -> None:
    product = await _product(session)

    product.available_quantity = -1

    with pytest.raises(IntegrityError, match="ck_products_quantity_non_negative"):
        await session.flush()


async def test_negative_price_is_rejected(session: AsyncSession) -> None:
    session.add(Product(sku="S1", name="n", price=Decimal("-1"), available_quantity=0))

    with pytest.raises(IntegrityError, match="ck_products_price_non_negative"):
        await session.flush()


async def test_duplicate_sku_is_rejected(session: AsyncSession) -> None:
    await _product(session, "DUP")
    session.add(Product(sku="DUP", name="n", price=Decimal("1"), available_quantity=0))

    with pytest.raises(IntegrityError, match="uq_products_sku"):
        await session.flush()


async def test_server_defaults_for_version_and_active(session: AsyncSession) -> None:
    session.add(Product(sku="S1", name="n", price=Decimal("1")))
    await session.flush()

    row = (
        await session.execute(text("SELECT available_quantity, version, active FROM products"))
    ).one()

    assert tuple(row) == (0, 0, True)


async def test_zero_delta_movement_is_rejected(session: AsyncSession) -> None:
    product = await _product(session)
    session.add(StockMovement(product_id=product.id, delta=0, reason=MovementReason.RESTOCK))

    with pytest.raises(IntegrityError, match="ck_stock_movements_delta_non_zero"):
        await session.flush()


async def test_order_item_quantity_must_be_positive(session: AsyncSession) -> None:
    product = await _product(session)
    order = Order(status=OrderStatus.PENDING)
    session.add(order)
    await session.flush()
    session.add(
        OrderItem(order_id=order.id, product_id=product.id, quantity=0, unit_price=Decimal("1"))
    )

    with pytest.raises(IntegrityError, match="ck_order_items_quantity_positive"):
        await session.flush()


async def test_same_product_twice_in_one_order_is_rejected(session: AsyncSession) -> None:
    product = await _product(session)
    order = Order(status=OrderStatus.PENDING)
    session.add(order)
    await session.flush()
    for _ in range(2):
        session.add(
            OrderItem(order_id=order.id, product_id=product.id, quantity=1, unit_price=Decimal("1"))
        )

    with pytest.raises(IntegrityError, match="pk_order_items"):
        await session.flush()


async def test_invalid_order_status_is_rejected(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="ck_orders_status"):
        await session.execute(text("INSERT INTO orders (status) VALUES ('BOGUS')"))


async def test_order_defaults_and_updated_at_changes(session: AsyncSession) -> None:
    order = Order(status=OrderStatus.PENDING)
    session.add(order)
    await session.commit()
    await session.refresh(order)
    assert order.failure_reason is None
    created, first_update = order.created_at, order.updated_at

    order.status = OrderStatus.CONFIRMED
    await session.commit()
    await session.refresh(order)

    assert order.created_at == created
    assert order.updated_at >= first_update
