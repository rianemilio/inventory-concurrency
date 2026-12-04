import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.retry import RetryPolicy, retry_async
from app.domain.errors import (
    IdempotencyKeyReusedError,
    ProductNotFoundError,
    RequestInProgressError,
)
from app.domain.models import Product, RestockKey, StockMovement
from app.services.idempotency import hash_request
from app.services.products import get_product
from app.stock.base import StockReserver

logger = logging.getLogger(__name__)

# A key can be purged between our conflict on it and our lookup of it; try again a few times.
_CLAIM_ATTEMPTS = 3


class _RestockKeyTaken(Exception):
    """Internal: the key already belongs to a restock. Raising it rolls the transaction back."""


@dataclass(frozen=True, slots=True)
class Restocked:
    product: Product
    replayed: bool  # the answer to a repeated Idempotency-Key: the stock was not added again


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

    async def restock(
        self, product_id: int, quantity: int, *, idempotency_key: str | None = None
    ) -> Restocked:
        """Add stock through the active strategy. Returns the product as this transaction
        left it, so the response matches what was just written.

        With an idempotency key, repeating the request does not add the stock again: it returns
        the product as it is now, marked as a replay."""
        request_hash = (
            hash_request([(product_id, quantity)]) if idempotency_key is not None else None
        )

        async def attempt() -> Product:
            async with self._sessionmaker() as session, session.begin():
                if idempotency_key is not None and request_hash is not None:
                    await self._claim(session, idempotency_key, request_hash, product_id)
                await self._reserver.restock(session, product_id, quantity)
                return await session.scalar(
                    select(Product)
                    .where(Product.id == product_id)
                    .execution_options(populate_existing=True)
                ) or await get_product(session, product_id)

        for _ in range(_CLAIM_ATTEMPTS):
            try:
                product = await retry_async(attempt, self._retry)
            except _RestockKeyTaken:
                assert idempotency_key is not None and request_hash is not None
                replay = await self._replay(idempotency_key, request_hash)
                if replay is not None:
                    return replay
                continue  # the key was purged between our conflict and our lookup
            logger.info("stock restocked", extra={"product_id": product_id, "quantity": quantity})
            return Restocked(product, replayed=False)
        raise RequestInProgressError

    async def _claim(
        self, session: AsyncSession, key: str, request_hash: str, product_id: int
    ) -> None:
        """Bind the key to this restock, in the transaction that performs it.

        The product is checked first: the key has a foreign key to it, and an unknown product
        must be the 404 it always was, not a constraint error. ON CONFLICT DO NOTHING waits if
        another transaction is inserting the same key and says "nothing inserted" once it
        commits, so a loser never touches the stock."""
        if await session.scalar(select(Product.id).where(Product.id == product_id)) is None:
            raise ProductNotFoundError(product_id)
        claimed = await session.scalar(
            pg_insert(RestockKey)
            .values(key=key, request_hash=request_hash, product_id=product_id)
            .on_conflict_do_nothing(index_elements=[RestockKey.key])
            .returning(RestockKey.key)
        )
        if claimed is None:
            raise _RestockKeyTaken  # rolls the transaction back: no stock was added

    async def _replay(self, key: str, request_hash: str) -> Restocked | None:
        async with self._sessionmaker() as session:
            record = await session.get(RestockKey, key)
            if record is None:
                return None
            if record.request_hash != request_hash:
                raise IdempotencyKeyReusedError
            product = await get_product(session, record.product_id)
        logger.info("idempotent replay", extra={"product_id": record.product_id})
        return Restocked(product, replayed=True)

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
