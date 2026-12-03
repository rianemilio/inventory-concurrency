from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.domain.errors import DuplicateSkuError, ProductNotFoundError
from app.services import products as service

router = APIRouter(prefix="/products", tags=["products"])

Price = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class ProductCreate(BaseModel):
    sku: Annotated[str, Field(min_length=1, max_length=64)]
    name: Annotated[str, Field(min_length=1, max_length=200)]
    price: Price
    initial_quantity: Annotated[int, Field(ge=0)] = 0


class ProductUpdate(BaseModel):
    # SKU and quantity are intentionally absent. Unknown fields are rejected so a
    # client sending "available_quantity" gets a 422 instead of a silent no-op.
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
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


def _not_found(exc: ProductNotFoundError) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_product(body: ProductCreate, session: SessionDep) -> ProductRead:
    try:
        product = await service.create_product(session, **body.model_dump())
    except DuplicateSkuError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return ProductRead.model_validate(product)


@router.get("")
async def list_products(
    session: SessionDep,
    include_inactive: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ProductRead]:
    products = await service.list_products(
        session, include_inactive=include_inactive, limit=limit, offset=offset
    )
    return [ProductRead.model_validate(p) for p in products]


@router.get("/{product_id}")
async def get_product(product_id: int, session: SessionDep) -> ProductRead:
    try:
        return ProductRead.model_validate(await service.get_product(session, product_id))
    except ProductNotFoundError as exc:
        raise _not_found(exc) from exc


@router.patch("/{product_id}")
async def update_product(product_id: int, body: ProductUpdate, session: SessionDep) -> ProductRead:
    try:
        product = await service.update_product(
            session, product_id, **body.model_dump(exclude_unset=True)
        )
    except ProductNotFoundError as exc:
        raise _not_found(exc) from exc
    return ProductRead.model_validate(product)


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product(product_id: int, session: SessionDep) -> Response:
    try:
        await service.deactivate_product(session, product_id)
    except ProductNotFoundError as exc:
        raise _not_found(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
