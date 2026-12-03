from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, status
from pydantic import BaseModel, Field

from app.api.deps import PaymentGatewayDep, SessionmakerDep
from app.domain.enums import OrderStatus
from app.services import orders as service

router = APIRouter(prefix="/orders", tags=["orders"])


class OrderItemIn(BaseModel):
    product_id: int
    quantity: Annotated[int, Field(gt=0)]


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
    created_at: datetime
    items: list[OrderItemOut]
    total: Decimal

    @classmethod
    def from_details(cls, details: service.OrderDetails) -> "OrderRead":
        order = details.order
        return cls(
            id=order.id,
            status=order.status,
            failure_reason=order.failure_reason,
            created_at=order.created_at,
            items=[
                OrderItemOut(product_id=i.product_id, quantity=i.quantity, unit_price=i.unit_price)
                for i in details.items
            ],
            total=details.total,
        )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_order(
    body: OrderCreate, sessionmaker: SessionmakerDep, gateway: PaymentGatewayDep
) -> OrderRead:
    lines = [service.OrderLine(i.product_id, i.quantity) for i in body.items]
    return OrderRead.from_details(await service.place_order(sessionmaker, gateway, lines))


@router.get("/{order_id}")
async def get_order(order_id: int, sessionmaker: SessionmakerDep) -> OrderRead:
    return OrderRead.from_details(await service.get_order(sessionmaker, order_id))
