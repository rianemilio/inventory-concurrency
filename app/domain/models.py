from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.domain.enums import MovementReason, OrderStatus

# Enums are stored as VARCHAR + CHECK instead of native PostgreSQL ENUM types:
# adding a value later is a simple constraint change, not an ALTER TYPE.
# `values_callable` stores the enum *values* ("PENDING") rather than member names.


def _enum_values(enum_class: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_class]


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="price_non_negative"),
        CheckConstraint("available_quantity >= 0", name="quantity_non_negative"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    available_quantity: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # Used by the optimistic strategy: bumped on every stock change.
    version: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        # Only PENDING orders are ever looked up by age (by the reaper), and there are few of
        # them, so the index only contains those rows.
        Index(
            "ix_orders_pending_created_at",
            "created_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    status: Mapped[OrderStatus] = mapped_column(
        Enum(
            OrderStatus,
            name="status",
            native_enum=False,
            length=16,
            create_constraint=True,
            values_callable=_enum_values,
        )
    )
    failure_reason: Mapped[str | None] = mapped_column(String(500))
    # The product that made the order fail, when one did (not enough stock). Kept so that the
    # failure can be reported again later, for example when a request is replayed.
    failure_product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (CheckConstraint("quantity > 0", name="quantity_positive"),)

    # Composite PK also enforces "no duplicated product in the same order".
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), primary_key=True)
    quantity: Mapped[int] = mapped_column(Integer)
    # Snapshot of Product.price at order time: later price changes don't rewrite history.
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))


class StockMovement(Base):
    """Append-only ledger. Invariant: SUM(delta) per product == available_quantity."""

    __tablename__ = "stock_movements"
    __table_args__ = (
        CheckConstraint("delta <> 0", name="delta_non_zero"),
        Index("ix_stock_movements_product_id_created_at", "product_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[MovementReason] = mapped_column(
        Enum(
            MovementReason,
            name="reason",
            native_enum=False,
            length=16,
            create_constraint=True,
            values_callable=_enum_values,
        )
    )
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdempotencyKey(Base):
    """A client-chosen key bound to the order that its request created.

    It is inserted in the same transaction as the order (Tx1), so a key never exists without
    its order, and a crash cannot leave one pointing at nothing. The primary key makes the
    claim race-free: two requests with the same key cannot both insert it."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (Index("ix_idempotency_keys_created_at", "created_at"),)

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    # SHA-256 of the canonical request: tells a replay from a different request using the key.
    request_hash: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RestockKey(Base):
    """Idempotency key of a restock. Separate from IdempotencyKey because a restock creates no
    order to point at; the key is scoped to this endpoint.

    It is inserted in the same transaction that adds the stock, so the key exists exactly when
    the stock was added: there is no "in progress" state, and a failed restock leaves no key."""

    __tablename__ = "restock_idempotency_keys"
    __table_args__ = (Index("ix_restock_idempotency_keys_created_at", "created_at"),)

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    # Deliberately NOT a foreign key. An FK makes every insert take a FOR KEY SHARE lock on the
    # product row, and the pessimistic strategy then asks for FOR UPDATE on that same row: two
    # transactions each holding a key share and waiting for the other's deadlock (found by the
    # concurrency tests). The product is checked to exist before the key is claimed.
    product_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
