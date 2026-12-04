from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Response, status
from pydantic import BaseModel, Field

from app.api.deps import OrderServiceDep
from app.api.params import BodyId, IdempotencyKeyHeader, OrderId, Quantity
from app.domain.enums import OrderStatus
from app.services.orders import OrderDetails, OrderLine

router = APIRouter(prefix="/orders", tags=["orders"])


class OrderItemIn(BaseModel):
    product_id: BodyId
    quantity: Quantity


class OrderCreate(BaseModel):
    items: Annotated[list[OrderItemIn], Field(min_length=1)]


class OrderItemOut(BaseModel):
    product_id: int
    quantity: int
    unit_price: Decimal


class OrderRead(BaseModel):
    id: int
    status: OrderStatus
    failure_reason: str | None
    failure_product_id: int | None
    created_at: datetime
    items: list[OrderItemOut]
    total: Decimal

    @classmethod
    def from_details(cls, details: OrderDetails) -> "OrderRead":
        order = details.order
        return cls(
            id=order.id,
            status=order.status,
            failure_reason=order.failure_reason,
            failure_product_id=order.failure_product_id,
            created_at=order.created_at,
            items=[
                OrderItemOut(product_id=i.product_id, quantity=i.quantity, unit_price=i.unit_price)
                for i in details.items
            ],
            total=details.total,
        )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_order(
    body: OrderCreate,
    service: OrderServiceDep,
    response: Response,
    idempotency_key: IdempotencyKeyHeader = None,
) -> OrderRead:
    """Place an order. Send an Idempotency-Key header to make retries safe: repeating the
    request (same key, same content) returns the original order instead of creating another."""
    lines = [OrderLine(i.product_id, i.quantity) for i in body.items]
    details = await service.place_order(lines, idempotency_key=idempotency_key)
    if details.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return OrderRead.from_details(details)


@router.get("/{order_id}")
async def get_order(order_id: OrderId, service: OrderServiceDep) -> OrderRead:
    return OrderRead.from_details(await service.get_order(order_id))


@router.post("/{order_id}/cancel")
async def cancel_order(order_id: OrderId, service: OrderServiceDep) -> OrderRead:
    return OrderRead.from_details(await service.cancel_order(order_id))
