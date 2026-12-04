from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason, OrderStatus
from app.domain.models import Order, Product, StockMovement
from tests.support.gateways import DecliningPaymentGateway, RecordingPaymentGateway


async def _product(client: AsyncClient, sku: str, price: str = "10.00", stock: int = 10) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": price, "initial_quantity": stock}
    )
    return response.json()["id"]


async def _order(client: AsyncClient, *items: tuple[int, int]) -> Response:
    body = {"items": [{"product_id": p, "quantity": q} for p, q in items]}
    return await client.post("/orders", json=body)


async def _stock(session: AsyncSession, product_id: int) -> int:
    await session.rollback()  # end the previous snapshot so we read fresh data
    return (
        await session.scalar(select(Product.available_quantity).where(Product.id == product_id))
        or 0
    )


async def _count(session: AsyncSession, model: Any) -> int:
    await session.rollback()
    return await session.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture
def recorder(app: FastAPI) -> Iterator[RecordingPaymentGateway]:
    gateway = RecordingPaymentGateway()
    original = app.state.payment_gateway
    app.state.payment_gateway = gateway
    yield gateway
    app.state.payment_gateway = original


@pytest.fixture
def declining(app: FastAPI) -> Iterator[None]:
    original = app.state.payment_gateway
    app.state.payment_gateway = DecliningPaymentGateway()
    yield
    app.state.payment_gateway = original


async def test_successful_order_is_confirmed_and_debits_stock(
    client: AsyncClient, session: AsyncSession, recorder: RecordingPaymentGateway
) -> None:
    a = await _product(client, "A", "10.00", stock=10)
    b = await _product(client, "B", "2.50", stock=5)

    response = await _order(client, (a, 3), (b, 2))

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "CONFIRMED"
    assert body["failure_reason"] is None
    assert body["failure_product_id"] is None
    assert Decimal(body["total"]) == Decimal("35.00")
    assert [(i["product_id"], i["quantity"], i["unit_price"]) for i in body["items"]] == [
        (a, 3, "10.00"),
        (b, 2, "2.50"),
    ]
    assert await _stock(session, a) == 7
    assert await _stock(session, b) == 3
    assert recorder.charges == [(body["id"], Decimal("35.00"))]


async def test_successful_order_writes_order_movements_and_bumps_version(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A", stock=10)

    order_id = (await _order(client, (a, 4))).json()["id"]

    await session.rollback()
    movements = (
        await session.scalars(
            select(StockMovement).where(StockMovement.reason == MovementReason.ORDER)
        )
    ).all()
    assert [(m.product_id, m.delta, m.order_id) for m in movements] == [(a, -4, order_id)]
    assert (await client.get(f"/products/{a}")).json()["version"] == 1


async def test_ledger_matches_stock_after_orders(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A", stock=10)
    for quantity in (3, 2, 4):
        await _order(client, (a, quantity))
    await _order(client, (a, 5))  # fails: only 1 left

    await session.rollback()
    ledger = await session.scalar(
        select(func.sum(StockMovement.delta)).where(StockMovement.product_id == a)
    )
    assert ledger == await _stock(session, a) == 1


async def test_unit_price_is_a_snapshot(client: AsyncClient) -> None:
    a = await _product(client, "A", "10.00")
    order_id = (await _order(client, (a, 1))).json()["id"]

    await client.patch(f"/products/{a}", json={"price": "99.00"})

    fetched = (await client.get(f"/orders/{order_id}")).json()
    assert fetched["items"][0]["unit_price"] == "10.00"
    assert Decimal(fetched["total"]) == Decimal("10.00")


async def test_insufficient_stock_on_last_item_changes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A", stock=10)
    b = await _product(client, "B", stock=10)
    c = await _product(client, "C", stock=1)

    response = await _order(client, (a, 2), (b, 2), (c, 5))

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == "FAILED"
    assert body["product_id"] == c
    assert f"product {c}" in body["reason"]
    # The first two items were reserved inside Tx2 and must have been rolled back.
    assert await _stock(session, a) == 10
    assert await _stock(session, b) == 10
    assert await _stock(session, c) == 1
    await session.rollback()
    assert (
        await session.scalar(
            select(func.count())
            .select_from(StockMovement)
            .where(StockMovement.reason == MovementReason.ORDER)
        )
        == 0
    )
    assert (await client.get(f"/products/{a}")).json()["version"] == 0


async def test_failed_order_is_recorded_and_queryable(client: AsyncClient) -> None:
    a = await _product(client, "A", stock=1)

    failed = (await _order(client, (a, 5))).json()
    fetched = await client.get(f"/orders/{failed['order_id']}")

    assert fetched.status_code == 200
    assert fetched.json()["status"] == "FAILED"
    assert fetched.json()["failure_reason"] == failed["reason"]
    assert fetched.json()["failure_product_id"] == a  # which product ran out is kept
    assert fetched.json()["items"][0]["quantity"] == 5  # what the client asked for is kept


async def test_payment_failure_rolls_back_the_whole_reservation(
    client: AsyncClient, session: AsyncSession, declining: None
) -> None:
    a = await _product(client, "A", stock=10)
    b = await _product(client, "B", stock=10)

    response = await _order(client, (a, 3), (b, 4))

    assert response.status_code == 409
    body = response.json()
    assert body["status"] == "FAILED"
    assert "card declined" in body["reason"]
    assert body["product_id"] is None
    # A payment failure has no culprit product, and a stored failure says so too.
    assert (await client.get(f"/orders/{body['order_id']}")).json()["failure_product_id"] is None
    assert await _stock(session, a) == 10
    assert await _stock(session, b) == 10
    assert await _count(session, StockMovement) == 2  # only the two INITIAL ones
    await session.rollback()
    order = await session.get(Order, body["order_id"])
    assert order is not None
    assert order.status == OrderStatus.FAILED


async def test_duplicated_product_returns_422_and_writes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A")

    response = await _order(client, (a, 1), (a, 2))

    assert response.status_code == 422
    assert "Duplicated" in response.json()["detail"]
    assert await _count(session, Order) == 0
    assert await _stock(session, a) == 10


async def test_unknown_product_returns_422_and_writes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A")

    response = await _order(client, (a, 1), (999, 1))

    assert response.status_code == 422
    assert "Unknown" in response.json()["detail"]
    assert await _count(session, Order) == 0
    assert await _stock(session, a) == 10


async def test_inactive_product_returns_422(client: AsyncClient, session: AsyncSession) -> None:
    a = await _product(client, "A")
    await client.delete(f"/products/{a}")

    response = await _order(client, (a, 1))

    assert response.status_code == 422
    assert "Inactive" in response.json()["detail"]
    assert await _count(session, Order) == 0


async def test_malformed_bodies_return_422(client: AsyncClient, session: AsyncSession) -> None:
    a = await _product(client, "A")

    assert (await _order(client, (a, 0))).status_code == 422
    assert (await _order(client, (a, -1))).status_code == 422
    assert (await client.post("/orders", json={"items": []})).status_code == 422
    assert (await client.post("/orders", json={})).status_code == 422
    assert await _count(session, Order) == 0


async def test_get_unknown_order_returns_404(client: AsyncClient) -> None:
    assert (await client.get("/orders/999")).status_code == 404
