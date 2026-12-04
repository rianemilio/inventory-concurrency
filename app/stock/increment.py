from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.errors import ProductNotFoundError, StockLimitExceededError
from app.domain.limits import MAX_INT32
from app.domain.models import Product


async def add_stock(session: AsyncSession, product_id: int, quantity: int) -> None:
    """Add units to a product with one atomic statement (no read first, no version check).

    `qty = qty + :q` cannot lose an update, so adding stock (restock, cancellation) never
    needs a retry. The only thing that can stop it is the INTEGER limit of the column."""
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
