from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import StockServiceDep
from app.api.params import (
    IdempotencyKeyHeader,
    InitialQuantity,
    Limit,
    Offset,
    ProductId,
    ProductName,
    Quantity,
    Sku,
)
from app.db.session import get_session
from app.domain.enums import MovementReason
from app.services import products as service

router = APIRouter(prefix="/products", tags=["products"])

Price = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class ProductCreate(BaseModel):
    sku: Sku
    name: ProductName
    price: Price
    initial_quantity: InitialQuantity = 0


class ProductUpdate(BaseModel):
    # SKU and quantity are intentionally absent. Unknown fields are rejected so a
    # client sending "available_quantity" gets a 422 instead of a silent no-op.
    model_config = ConfigDict(extra="forbid")

    name: ProductName | None = None
    price: Price | None = None
    active: bool | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    name: str
    price: Decimal
    available_quantity: int
    version: int
    active: bool


class RestockRequest(BaseModel):
    quantity: Quantity


class MovementRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    delta: int
    reason: MovementReason
    order_id: int | None
    created_at: datetime


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_product(body: ProductCreate, session: SessionDep) -> ProductRead:
    product = await service.create_product(session, **body.model_dump())
    return ProductRead.model_validate(product)


@router.get("")
async def list_products(
    session: SessionDep,
    include_inactive: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[ProductRead]:
    products = await service.list_products(
        session, include_inactive=include_inactive, limit=limit, offset=offset
    )
    return [ProductRead.model_validate(p) for p in products]


@router.get("/{product_id}")
async def get_product(product_id: ProductId, session: SessionDep) -> ProductRead:
    return ProductRead.model_validate(await service.get_product(session, product_id))


@router.patch("/{product_id}")
async def update_product(
    product_id: ProductId, body: ProductUpdate, session: SessionDep
) -> ProductRead:
    product = await service.update_product(
        session, product_id, **body.model_dump(exclude_unset=True)
    )
    return ProductRead.model_validate(product)


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product(product_id: ProductId, session: SessionDep) -> Response:
    await service.deactivate_product(session, product_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{product_id}/restock")
async def restock_product(
    product_id: ProductId,
    body: RestockRequest,
    stock: StockServiceDep,
    response: Response,
    idempotency_key: IdempotencyKeyHeader = None,
) -> ProductRead:
    """Add stock. Send an Idempotency-Key header to make retries safe: repeating the request
    (same key, same product and quantity) does not add the stock a second time."""
    restocked = await stock.restock(product_id, body.quantity, idempotency_key=idempotency_key)
    if restocked.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return ProductRead.model_validate(restocked.product)


@router.get("/{product_id}/movements")
async def list_movements(
    product_id: ProductId,
    stock: StockServiceDep,
    limit: Limit = 50,
    offset: Offset = 0,
) -> list[MovementRead]:
    movements = await stock.movements(product_id, limit=limit, offset=offset)
    return [MovementRead.model_validate(m) for m in movements]
