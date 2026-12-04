from collections.abc import Sequence
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models import OrderItem


class StockReserver(Protocol):
    """Strategy for changing stock safely under concurrency.

    Both methods run inside the caller's transaction (Tx2 of an order, or a cancellation)
    and must write the matching StockMovement rows. `items` come sorted by product id.
    Implementations differ only in *how* they avoid lost updates."""

    async def reserve(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        """Take stock for the order. Raises InsufficientStockError (never retried) or
        OptimisticConflictError (retried by the caller)."""
        ...

    async def release(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        """Give the order's stock back (cancellation of a CONFIRMED order)."""
        ...

    async def restock(self, session: AsyncSession, product_id: int, quantity: int) -> None:
        """Add incoming stock (a RESTOCK movement, no order). Raises ProductNotFoundError."""
        ...
