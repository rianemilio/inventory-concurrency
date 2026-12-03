from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.errors import DuplicateSkuError, ProductNotFoundError
from app.domain.models import Product, StockMovement


async def create_product(
    session: AsyncSession,
    *,
    sku: str,
    name: str,
    price: Decimal,
    initial_quantity: int = 0,
) -> Product:
    """Create a product. Initial stock is recorded as an INITIAL movement in the same
    transaction, so SUM(delta) == available_quantity holds from the first instant."""
    product = Product(sku=sku, name=name, price=price, available_quantity=initial_quantity)
    session.add(product)
    try:
        await session.flush()  # assigns product.id and surfaces a duplicated SKU now
    except IntegrityError as exc:
        await session.rollback()
        # The unique constraint is the source of truth: it is race-free, unlike a
        # "SELECT then INSERT" check that two concurrent requests could both pass.
        if "uq_products_sku" in str(exc.orig):
            raise DuplicateSkuError(sku) from exc
        raise
    if initial_quantity > 0:  # the table forbids delta = 0
        session.add(
            StockMovement(
                product_id=product.id,
                delta=initial_quantity,
                reason=MovementReason.INITIAL,
            )
        )
    await session.commit()
    # server defaults (version, active) are only known after a refresh.
    await session.refresh(product)
    return product


async def get_product(session: AsyncSession, product_id: int) -> Product:
    product = await session.get(Product, product_id)
    if product is None:
        raise ProductNotFoundError(product_id)
    return product


async def list_products(
    session: AsyncSession,
    *,
    include_inactive: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Sequence[Product]:
    query = select(Product).order_by(Product.id).limit(limit).offset(offset)
    if not include_inactive:
        query = query.where(Product.active)
    return (await session.scalars(query)).all()


async def update_product(
    session: AsyncSession,
    product_id: int,
    *,
    name: str | None = None,
    price: Decimal | None = None,
    active: bool | None = None,
) -> Product:
    """Update catalog data only. Stock never changes here: it must go through a
    StockMovement (restock/orders), otherwise the ledger would drift."""
    product = await get_product(session, product_id)
    if name is not None:
        product.name = name
    if price is not None:
        product.price = price
    if active is not None:
        product.active = active
    await session.commit()
    await session.refresh(product)
    return product


async def deactivate_product(session: AsyncSession, product_id: int) -> None:
    """Soft delete: orders and movements keep referencing the row. Idempotent."""
    product = await get_product(session, product_id)
    product.active = False
    await session.commit()
