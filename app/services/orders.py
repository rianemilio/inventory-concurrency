"""Order placement as three independent transactions.

    Tx1  validate + insert order (PENDING) and its items       -> committed
    Tx2  lock order, lock products, debit stock, write ORDER
         movements, charge payment, mark CONFIRMED             -> committed, or rolled back
    Tx3  only if Tx2 failed: mark the order FAILED             -> committed

Why not a single transaction? If it rolled back, the failed order would disappear with it.
We want a durable FAILED record, so the PENDING row must be committed *before* Tx2 starts
and the failure written *after* Tx2's rollback.

Lock order (to avoid deadlocks): the order row first, then products by ascending id.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import MovementReason, OrderStatus
from app.domain.errors import (
    InsufficientStockError,
    InvalidOrderError,
    OrderFailedError,
    OrderNotFoundError,
    OrderNotPendingError,
    PaymentFailedError,
)
from app.domain.models import Order, OrderItem, Product, StockMovement
from app.payment.gateway import PaymentGateway

type Sessionmaker = async_sessionmaker[AsyncSession]


@dataclass(frozen=True, slots=True)
class OrderLine:
    product_id: int
    quantity: int


@dataclass(frozen=True, slots=True)
class OrderDetails:
    order: Order
    items: Sequence[OrderItem]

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


async def place_order(
    sessionmaker: Sessionmaker, gateway: PaymentGateway, lines: Sequence[OrderLine]
) -> OrderDetails:
    validate_lines(lines)
    order_id = await _create_pending(sessionmaker, lines)
    try:
        await _confirm(sessionmaker, gateway, order_id)
    except (InsufficientStockError, PaymentFailedError) as exc:
        # Tx2 was rolled back by now: no stock was taken, no movement was written.
        await _mark_failed(sessionmaker, order_id, str(exc))
        product_id = exc.product_id if isinstance(exc, InsufficientStockError) else None
        raise OrderFailedError(order_id, str(exc), product_id) from exc
    except OrderNotPendingError:
        raise  # someone else already decided this order; do not overwrite their outcome
    except Exception:
        # Unexpected failure (e.g. database error): do not leave the order PENDING forever.
        await _mark_failed(sessionmaker, order_id, "Internal error while processing the order")
        raise
    return await get_order(sessionmaker, order_id)


async def get_order(sessionmaker: Sessionmaker, order_id: int) -> OrderDetails:
    async with sessionmaker() as session:
        order = await session.get(Order, order_id)
        if order is None:
            raise OrderNotFoundError(order_id)
        items = await _load_items(session, order_id)
        return OrderDetails(order, items)


async def _load_items(session: AsyncSession, order_id: int) -> Sequence[OrderItem]:
    query = select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.product_id)
    return (await session.scalars(query)).all()


async def _create_pending(sessionmaker: Sessionmaker, lines: Sequence[OrderLine]) -> int:
    """Tx1. Raising inside rolls everything back, so an invalid order leaves no trace."""
    ids = sorted(line.product_id for line in lines)
    async with sessionmaker() as session, session.begin():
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


async def _confirm(sessionmaker: Sessionmaker, gateway: PaymentGateway, order_id: int) -> None:
    """Tx2. Any exception leaves the database exactly as it was before this call."""
    async with sessionmaker() as session, session.begin():
        # FOR UPDATE on the order serializes us against a concurrent cancel of the same order.
        order = await session.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if order is None or order.status != OrderStatus.PENDING:
            raise OrderNotPendingError(order_id, order.status if order else None)

        items = await _load_items(session, order_id)
        # Lock products in ascending id order: two orders with the same products in
        # different request order would otherwise lock them crosswise and deadlock.
        products = {
            p.id: p
            for p in await session.scalars(
                select(Product)
                .where(Product.id.in_([i.product_id for i in items]))
                .order_by(Product.id)
                .with_for_update()
            )
        }

        total = Decimal("0.00")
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
            total += item.unit_price * item.quantity

        # Known limitation: the charge runs while row locks are held (see README).
        await gateway.charge(order_id, total)
        order.status = OrderStatus.CONFIRMED


async def _mark_failed(sessionmaker: Sessionmaker, order_id: int, reason: str) -> None:
    """Tx3. The status guard means we never overwrite an order that is no longer PENDING."""
    async with sessionmaker() as session, session.begin():
        await session.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == OrderStatus.PENDING)
            .values(status=OrderStatus.FAILED, failure_reason=reason)
        )
