from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.errors import (
    InsufficientStockError,
    OptimisticConflictError,
    ProductNotFoundError,
    StockLimitExceededError,
)
from app.domain.limits import MAX_INT32
from app.domain.models import OrderItem, Product, StockMovement


class _Snapshot(NamedTuple):
    quantity: int
    version: int


class OptimisticStockReserver:
    """Change first, detect conflicts after: no row locks while deciding.

    Reserve reads (quantity, version) and then runs one atomic statement:

        UPDATE products SET qty = qty - :q, version = version + 1
        WHERE id = :id AND version = :seen_version AND qty >= :q

    If another transaction touched the product in between, the version no longer matches,
    zero rows are updated and we must find out why:
      - stock is now too low  -> InsufficientStockError (a real business failure)
      - stock is still enough -> OptimisticConflictError (we merely lost a race; the caller
        re-runs the whole transaction, see app/db/retry.py)

    Cheaper than locking when conflicts are rare; under heavy contention on one product,
    losers redo work, which is exactly what the benchmark measures."""

    async def reserve(
        self, session: AsyncSession, order_id: int, items: Sequence[OrderItem]
    ) -> None:
        for item in items:
            seen = await _read(session, item.product_id)
            if seen.quantity < item.quantity:
                raise InsufficientStockError(item.product_id, item.quantity, seen.quantity)
            updated = await session.scalar(
                update(Product)
                .where(
                    Product.id == item.product_id,
                    Product.version == seen.version,
                    Product.available_quantity >= item.quantity,
                )
                .values(
                    available_quantity=Product.available_quantity - item.quantity,
                    version=Product.version + 1,
                )
                .returning(Product.id)
            )
            if updated is None:
                # Zero rows: re-read to tell "lost a race" from "really out of stock".
                now = await _read(session, item.product_id)
                if now.quantity < item.quantity:
                    raise InsufficientStockError(item.product_id, item.quantity, now.quantity)
                raise OptimisticConflictError(item.product_id)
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
        # Adding stock back cannot lose an update: `qty = qty + :q` is atomic, so no version
        # predicate is needed. The only thing that can stop it is the INTEGER limit.
        for item in items:
            await _add(session, item.product_id, item.quantity)
            session.add(
                StockMovement(
                    product_id=item.product_id,
                    delta=item.quantity,
                    reason=MovementReason.CANCELLATION,
                    order_id=order_id,
                )
            )

    async def restock(self, session: AsyncSession, product_id: int, quantity: int) -> None:
        await _add(session, product_id, quantity)  # same reasoning as release
        session.add(
            StockMovement(product_id=product_id, delta=quantity, reason=MovementReason.RESTOCK)
        )


async def _add(session: AsyncSession, product_id: int, quantity: int) -> None:
    updated = await session.scalar(
        update(Product)
        .where(Product.id == product_id, Product.available_quantity <= MAX_INT32 - quantity)
        .values(
            available_quantity=Product.available_quantity + quantity, version=Product.version + 1
        )
        .returning(Product.id)
    )
    if updated is None:  # no row: the product does not exist, or the sum would overflow
        exists = await session.scalar(select(Product.id).where(Product.id == product_id))
        if exists is None:
            raise ProductNotFoundError(product_id)
        raise StockLimitExceededError(product_id)


async def _read(session: AsyncSession, product_id: int) -> _Snapshot:
    # Column select (not the entity): the ORM identity map would hand back a stale object
    # after a conflict, hiding the very change we are trying to see.
    row = (
        await session.execute(
            select(Product.available_quantity, Product.version).where(Product.id == product_id)
        )
    ).one()
    return _Snapshot(row.available_quantity, row.version)
