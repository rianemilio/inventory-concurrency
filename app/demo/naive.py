import asyncio
from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.errors import InsufficientStockError
from app.domain.models import OrderItem, Product, StockMovement


class NaiveStockReserver:
    """The bug this project exists to prevent. For tests and the demo page only: it is not
    a LOCK_STRATEGY and build_reserver never returns it.

    read-check-write with no lock and no version, writing an *absolute* value computed from
    a possibly stale read. The pause makes the race window wide enough to hit every time.
    The CHECK (stock >= 0) still prevents negative stock, so the damage shows up as lost
    updates: orders are confirmed against stock that was already taken."""

    def __init__(self, pause: float = 0.05) -> None:
        self._pause = pause

    async def reserve(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        for item in items:
            quantity = await session.scalar(
                select(Product.available_quantity).where(Product.id == item.product_id)
            )
            if quantity is None or quantity < item.quantity:
                raise InsufficientStockError(item.product_id, item.quantity, quantity or 0)
            await asyncio.sleep(self._pause)  # everyone else reads the same value meanwhile
            await session.execute(
                update(Product)
                .where(Product.id == item.product_id)
                .values(available_quantity=quantity - item.quantity)  # absolute, not relative
            )
            session.add(
                StockMovement(
                    product_id=item.product_id,
                    delta=-item.quantity,
                    reason=MovementReason.ORDER,
                    order_id=order_id,
                )
            )

    async def release(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        raise NotImplementedError("the naive reserver only exists to demonstrate overselling")

    async def restock(self, session: AsyncSession, product_id: int, quantity: int) -> None:
        raise NotImplementedError("the naive reserver only exists to demonstrate overselling")
