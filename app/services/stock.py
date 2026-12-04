import logging
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.retry import RetryPolicy, retry_async
from app.domain.models import Product, StockMovement
from app.services.products import get_product
from app.stock.base import StockReserver

logger = logging.getLogger(__name__)


class StockService:
    """Stock changes that do not come from an order, plus the movement history."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        reserver: StockReserver,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._reserver = reserver
        self._retry = retry_policy or RetryPolicy()

    async def restock(self, product_id: int, quantity: int) -> Product:
        """Add stock through the active strategy. Returns the product as this transaction
        left it, so the response matches what was just written."""

        async def attempt() -> Product:
            async with self._sessionmaker() as session, session.begin():
                await self._reserver.restock(session, product_id, quantity)
                return await session.scalar(
                    select(Product)
                    .where(Product.id == product_id)
                    .execution_options(populate_existing=True)
                ) or await get_product(session, product_id)

        product = await retry_async(attempt, self._retry)
        logger.info("stock restocked", extra={"product_id": product_id, "quantity": quantity})
        return product

    async def movements(
        self, product_id: int, *, limit: int = 50, offset: int = 0
    ) -> Sequence[StockMovement]:
        """Newest first. Raises ProductNotFoundError for an unknown product."""
        async with self._sessionmaker() as session:
            await get_product(session, product_id)
            query = (
                select(StockMovement)
                .where(StockMovement.product_id == product_id)
                .order_by(StockMovement.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return (await session.scalars(query)).all()
