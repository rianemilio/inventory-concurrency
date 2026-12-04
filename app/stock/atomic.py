from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.errors import InsufficientStockError, ProductNotFoundError
from app.domain.models import OrderItem, Product, StockMovement
from app.stock.increment import add_stock


class AtomicStockReserver:
    """Check and debit in a single statement: no lock to take, no version to compare.

        UPDATE products SET qty = qty - :q, version = version + 1
        WHERE id = :id AND qty >= :q

    Under READ COMMITTED a concurrent UPDATE of the same row waits for the first one to
    finish and then re-evaluates its WHERE against the newest committed row. Because the
    "is there enough?" test and the debit are the same statement, nothing can slip in
    between them, so a lost update is impossible without any version column.

    Compared with the other two strategies:
      - it needs no SELECT ... FOR UPDATE round trip (pessimistic), and
      - it has no conflicts to detect and retry (optimistic): zero rows updated can only
        mean there is really not enough stock, so InsufficientStockError is final.

    Each row lock is taken by its own UPDATE, in the order of `items` (ascending product
    id), which keeps the lock order the other strategies use and so avoids deadlocks."""

    async def reserve(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        for item in items:
            updated = await session.scalar(
                update(Product)
                .where(Product.id == item.product_id, Product.available_quantity >= item.quantity)
                .values(
                    available_quantity=Product.available_quantity - item.quantity,
                    version=Product.version + 1,
                )
                .returning(Product.id)
            )
            if updated is None:
                # Only for the message: why the condition did not match.
                available = await session.scalar(
                    select(Product.available_quantity).where(Product.id == item.product_id)
                )
                if available is None:
                    raise ProductNotFoundError(item.product_id)
                raise InsufficientStockError(item.product_id, item.quantity, available)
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
        for item in items:
            await add_stock(session, item.product_id, item.quantity)
            session.add(
                StockMovement(
                    product_id=item.product_id,
                    delta=item.quantity,
                    reason=MovementReason.CANCELLATION,
                    order_id=order_id,
                )
            )

    async def restock(self, session: AsyncSession, product_id: int, quantity: int) -> None:
        await add_stock(session, product_id, quantity)
        session.add(
            StockMovement(product_id=product_id, delta=quantity, reason=MovementReason.RESTOCK)
        )
