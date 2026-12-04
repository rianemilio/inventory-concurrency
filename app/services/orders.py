"""Order placement as three independent transactions.

    Tx1  validate + insert order (PENDING) and its items       -> committed
    Tx2  lock order, lock products, debit stock, write ORDER
         movements, charge payment, mark CONFIRMED             -> committed, or rolled back
    Tx3  only if Tx2 failed: mark the order FAILED             -> committed

Why not a single transaction? If it rolled back, the failed order would disappear with it.
We want a durable FAILED record, so the PENDING row must be committed *before* Tx2 starts
and the failure written *after* Tx2's rollback.

Lock order (to avoid deadlocks): the order row first, then products by ascending id.
How the stock rows are protected is delegated to a StockReserver strategy (app/stock/).
Tx2 is wrapped in a retry: if it loses a race it is re-run from scratch.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.retry import RetryPolicy, retry_async
from app.domain.enums import OrderStatus
from app.domain.errors import (
    IdempotencyKeyReusedError,
    InsufficientStockError,
    InvalidOrderError,
    OptimisticConflictError,
    OrderFailedError,
    OrderNotCancellableError,
    OrderNotFoundError,
    OrderNotPendingError,
    PaymentFailedError,
    RequestInProgressError,
)
from app.domain.models import IdempotencyKey, Order, OrderItem, Product
from app.logging import bind_order
from app.payment.gateway import PaymentGateway
from app.services.idempotency import hash_request
from app.stock.base import StockReserver

logger = logging.getLogger(__name__)

type Sessionmaker = async_sessionmaker[AsyncSession]

# A key can be released between our conflict on it and our lookup of it; try again a few times.
_CLAIM_ATTEMPTS = 3


class _IdempotencyKeyTaken(Exception):
    """Internal: the key is already bound to another order. Raising it rolls Tx1 back."""


@dataclass(frozen=True, slots=True)
class OrderLine:
    product_id: int
    quantity: int


@dataclass(frozen=True, slots=True)
class OrderDetails:
    order: Order
    items: Sequence[OrderItem]
    replayed: bool = False  # the answer to a repeated Idempotency-Key, not a new order

    @property
    def total(self) -> Decimal:
        return sum((i.unit_price * i.quantity for i in self.items), Decimal("0.00"))


def validate_lines(lines: Sequence[OrderLine]) -> None:
    """Checks that need no database. Raises InvalidOrderError."""
    if not lines:
        raise InvalidOrderError("An order needs at least one item")
    for line in lines:
        if line.quantity <= 0:
            raise InvalidOrderError(f"Quantity for product {line.product_id} must be positive")
    ids = [line.product_id for line in lines]
    duplicated = sorted({i for i in ids if ids.count(i) > 1})
    if duplicated:
        raise InvalidOrderError(f"Duplicated products in order: {duplicated}")


class OrderService:
    """Places and reads orders. Holds the collaborators so callers pass them once."""

    def __init__(
        self,
        sessionmaker: Sessionmaker,
        gateway: PaymentGateway,
        reserver: StockReserver,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._gateway = gateway
        self._reserver = reserver
        self._retry = retry_policy or RetryPolicy()

    async def place_order(
        self, lines: Sequence[OrderLine], *, idempotency_key: str | None = None
    ) -> OrderDetails:
        """Place an order. With an idempotency key, repeating the request does not create a
        second order: it returns (or reports) the outcome of the first one."""
        validate_lines(lines)
        request_hash = (
            hash_request((line.product_id, line.quantity) for line in lines)
            if idempotency_key is not None
            else None
        )
        order_id: int | None = None
        for _ in range(_CLAIM_ATTEMPTS):
            try:
                order_id = await self._create_pending(lines, idempotency_key, request_hash)
                break
            except _IdempotencyKeyTaken:
                assert idempotency_key is not None and request_hash is not None
                replay = await self._replay(idempotency_key, request_hash)
                if replay is not None:
                    return replay
        if order_id is None:
            raise RequestInProgressError  # the key kept changing under us; ask to try again
        with bind_order(order_id):  # every log line below carries the order id
            logger.info("order created", extra={"items": len(lines)})
            try:
                # Each attempt is a brand-new Tx2: a conflict rolls everything back first.
                await retry_async(lambda: self._confirm(order_id), self._retry)
            except (InsufficientStockError, OptimisticConflictError, PaymentFailedError) as exc:
                # Tx2 was rolled back by now: no stock was taken, no movement was written.
                # OptimisticConflictError only reaches this point after retries ran out.
                product_id = None if isinstance(exc, PaymentFailedError) else exc.product_id
                await self._mark_failed(order_id, str(exc), product_id)
                logger.warning(
                    "order failed",
                    extra={"reason": str(exc), "product_id": product_id},
                )
                raise OrderFailedError(order_id, str(exc), product_id) from exc
            except OrderNotPendingError:
                raise  # someone else already decided this order; do not overwrite their outcome
            except Exception:
                # Unexpected failure (e.g. database error): do not leave the order PENDING.
                logger.exception("order processing crashed")
                await self._mark_failed(order_id, "Internal error while processing the order")
                if idempotency_key is not None:
                    # Nothing was reserved and the order is closed, so a retry with the same key
                    # may safely start over instead of being handed this internal error.
                    await self._release_key(idempotency_key, order_id)
                raise
            logger.info("order confirmed")
        return await self.get_order(order_id)

    async def cancel_order(self, order_id: int) -> OrderDetails:
        """PENDING: only the status changes. CONFIRMED: the stock goes back as well."""
        with bind_order(order_id):
            await retry_async(lambda: self._cancel(order_id), self._retry)
            logger.info("order cancelled")
        return await self.get_order(order_id)

    async def get_order(self, order_id: int) -> OrderDetails:
        async with self._sessionmaker() as session:
            order = await session.get(Order, order_id)
            if order is None:
                raise OrderNotFoundError(order_id)
            return OrderDetails(order, await _load_items(session, order_id))

    async def _create_pending(
        self, lines: Sequence[OrderLine], key: str | None, request_hash: str | None
    ) -> int:
        """Tx1. Raising inside rolls everything back, so an invalid order leaves no trace.

        The idempotency key, if any, is claimed in this same transaction, after the checks that
        can reject the request: an invalid request does not consume the key."""
        ids = sorted(line.product_id for line in lines)
        async with self._sessionmaker() as session, session.begin():
            products = {
                p.id: p for p in await session.scalars(select(Product).where(Product.id.in_(ids)))
            }
            missing = [i for i in ids if i not in products]
            if missing:
                raise InvalidOrderError(f"Unknown products: {missing}")
            inactive = [i for i in ids if not products[i].active]
            if inactive:
                raise InvalidOrderError(f"Inactive products: {inactive}")

            order = Order(status=OrderStatus.PENDING)
            session.add(order)
            await session.flush()
            if key is not None and request_hash is not None:
                # ON CONFLICT DO NOTHING waits if another transaction is inserting the same key,
                # and answers "nothing inserted" once it commits: no duplicate-key error to parse.
                claimed = await session.scalar(
                    pg_insert(IdempotencyKey)
                    .values(key=key, request_hash=request_hash, order_id=order.id)
                    .on_conflict_do_nothing(index_elements=[IdempotencyKey.key])
                    .returning(IdempotencyKey.key)
                )
                if claimed is None:
                    raise _IdempotencyKeyTaken  # rolls back the order inserted just above
            session.add_all(
                OrderItem(
                    order_id=order.id,
                    product_id=line.product_id,
                    quantity=line.quantity,
                    # Snapshot: later price changes must not rewrite this order.
                    unit_price=products[line.product_id].price,
                )
                for line in lines
            )
            return order.id

    async def _replay(self, key: str, request_hash: str) -> OrderDetails | None:
        """The answer for a key that is already taken, or None if it was released meanwhile.

        Derived from the order itself: a confirmed or cancelled order is returned as it is now,
        a failed one is reported as the same failure, and one still PENDING is "in progress"."""
        async with self._sessionmaker() as session:
            record = await session.get(IdempotencyKey, key)
            if record is None:
                return None
            if record.request_hash != request_hash:
                raise IdempotencyKeyReusedError
            order = await session.get(Order, record.order_id)
            assert order is not None  # the key and its order are created in one transaction
            items = await _load_items(session, order.id)
        with bind_order(order.id):
            logger.info("idempotent replay", extra={"order_status": order.status})
        match order.status:
            case OrderStatus.PENDING:
                raise RequestInProgressError(order.id)
            case OrderStatus.FAILED:
                raise OrderFailedError(
                    order.id,
                    order.failure_reason or "Order failed",
                    order.failure_product_id,
                    replayed=True,
                )
            case _:
                return OrderDetails(order, items, replayed=True)

    async def _release_key(self, key: str, order_id: int) -> None:
        """Best effort: if this fails too, the key stays bound to the (FAILED) order."""
        try:
            async with self._sessionmaker() as session, session.begin():
                await session.execute(
                    delete(IdempotencyKey).where(
                        IdempotencyKey.key == key, IdempotencyKey.order_id == order_id
                    )
                )
        except Exception:
            logger.exception("could not release the idempotency key")

    async def _confirm(self, order_id: int) -> None:
        """Tx2. Any exception leaves the database exactly as it was before this call."""
        async with self._sessionmaker() as session, session.begin():
            # FOR UPDATE on the order serializes us against a concurrent cancel of it.
            order = await session.scalar(
                select(Order).where(Order.id == order_id).with_for_update()
            )
            if order is None or order.status != OrderStatus.PENDING:
                raise OrderNotPendingError(order_id, order.status if order else None)

            items = await _load_items(session, order_id)
            await self._reserver.reserve(session, order_id, items)

            total = sum((i.unit_price * i.quantity for i in items), Decimal("0.00"))
            # Known limitation: the charge runs while row locks are held (see README).
            await self._gateway.charge(order_id, total)
            order.status = OrderStatus.CONFIRMED

    async def _cancel(self, order_id: int) -> None:
        async with self._sessionmaker() as session, session.begin():
            # Same first lock as Tx2. If a confirmation of this order is running, we wait for
            # it and then see CONFIRMED (and give the stock back); if we win, Tx2 will see
            # CANCELLED and abort. Either way the order ends up in a consistent state.
            order = await session.scalar(
                select(Order)
                .where(Order.id == order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if order is None:
                raise OrderNotFoundError(order_id)
            if order.status not in (OrderStatus.PENDING, OrderStatus.CONFIRMED):
                raise OrderNotCancellableError(order_id, order.status)
            if order.status == OrderStatus.CONFIRMED:
                items = await _load_items(session, order_id)
                await self._reserver.release(session, order_id, items)
                # The external call goes last. Anything that can fail on our side (such as the
                # stock limit) has already happened and would roll back with no effect outside;
                # and if the refund itself fails, the whole cancellation rolls back, so the
                # order stays CONFIRMED and can be cancelled again. Should the commit fail
                # after the refund went through, the retry refunds again: the gateway is
                # idempotent per order.
                total = sum((i.unit_price * i.quantity for i in items), Decimal("0.00"))
                await self._gateway.refund(order_id, total)
                logger.info("payment refunded", extra={"amount": str(total)})
            order.status = OrderStatus.CANCELLED

    async def _mark_failed(self, order_id: int, reason: str, product_id: int | None = None) -> None:
        """Tx3. The status guard means we never overwrite an order that is no longer PENDING."""
        async with self._sessionmaker() as session, session.begin():
            await session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
                .values(
                    status=OrderStatus.FAILED,
                    failure_reason=reason,
                    failure_product_id=product_id,
                )
            )


async def _load_items(session: AsyncSession, order_id: int) -> Sequence[OrderItem]:
    query = select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.product_id)
    return (await session.scalars(query)).all()
