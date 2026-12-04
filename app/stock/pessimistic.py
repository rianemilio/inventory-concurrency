from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.errors import (
    InsufficientStockError,
    ProductNotFoundError,
    StockLimitExceededError,
)
from app.domain.limits import MAX_INT32
from app.domain.models import OrderItem, Product, StockMovement


class PessimisticStockReserver:
    """Lock first, then change: SELECT ... FOR UPDATE on every product of the order.

    Concurrent orders for the same product queue up on the row lock, so the check
    "is there enough stock?" and the debit can never interleave with another order.
    Simple and always correct; the price is waiting while someone else holds the lock.
    Products are locked in ascending id order, so two orders can never lock the same
    pair in opposite order (the classic deadlock)."""

    async def reserve(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        products = await _lock_products(session, items)
        for item in items:
            product = products[item.product_id]
            if product.available_quantity < item.quantity:
                raise InsufficientStockError(product.id, item.quantity, product.available_quantity)
            product.available_quantity -= item.quantity
            product.version += 1
            session.add(
                StockMovement(
                    product_id=product.id,
                    delta=-item.quantity,
                    reason=MovementReason.ORDER,
                    order_id=order_id,
                )
            )

    async def release(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        products = await _lock_products(session, items)
        for item in items:
            product = products[item.product_id]
            _check_room(product, item.quantity)
            product.available_quantity += item.quantity
            product.version += 1
            session.add(
                StockMovement(
                    product_id=product.id,
                    delta=item.quantity,
                    reason=MovementReason.CANCELLATION,
                    order_id=order_id,
                )
            )

    async def restock(self, session: AsyncSession, product_id: int, quantity: int) -> None:
        product = await session.scalar(
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if product is None:
            raise ProductNotFoundError(product_id)
        _check_room(product, quantity)
        product.available_quantity += quantity
        product.version += 1
        session.add(
            StockMovement(product_id=product_id, delta=quantity, reason=MovementReason.RESTOCK)
        )


def _check_room(product: Product, quantity: int) -> None:
    if product.available_quantity + quantity > MAX_INT32:
        raise StockLimitExceededError(product.id)


async def _lock_products(session: AsyncSession, items: Sequence[OrderItem]) -> dict[int, Product]:
    query = (
        select(Product)
        .where(Product.id.in_([i.product_id for i in items]))
        .order_by(Product.id)
        .with_for_update()
        # The locked read must overwrite any copy already in the identity map: the row may
        # have changed since this session first loaded it.
        .execution_options(populate_existing=True)
    )
    return {p.id: p for p in await session.scalars(query)}
