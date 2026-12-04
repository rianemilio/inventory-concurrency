from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import MovementReason, OrderStatus
from app.domain.models import StockMovement
from tests.support.db import insert_order


async def _product(client: AsyncClient, sku: str, stock: int = 10) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": "10.00", "initial_quantity": stock}
    )
    return response.json()["id"]


async def _order(client: AsyncClient, *items: tuple[int, int]) -> Response:
    body = {"items": [{"product_id": p, "quantity": q} for p, q in items]}
    return await client.post("/orders", json=body)


async def _cancel(client: AsyncClient, order_id: int) -> Response:
    return await client.post(f"/orders/{order_id}/cancel")


async def test_cancelling_a_confirmed_order_returns_the_stock(client: AsyncClient) -> None:
    a = await _product(client, "A", 10)
    b = await _product(client, "B", 5)
    order_id = (await _order(client, (a, 3), (b, 2))).json()["id"]

    response = await _cancel(client, order_id)

    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    products = {p["id"]: p for p in (await client.get("/products")).json()}
    assert products[a]["available_quantity"] == 10
    assert products[b]["available_quantity"] == 5
    assert products[a]["version"] == 2  # one bump for the order, one for the cancellation


async def test_cancellation_writes_one_movement_per_item(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, "A")
    b = await _product(client, "B")
    order_id = (await _order(client, (a, 3), (b, 2))).json()["id"]

    await _cancel(client, order_id)

    movements = (
        await session.scalars(
            select(StockMovement)
            .where(StockMovement.reason == MovementReason.CANCELLATION)
            .order_by(StockMovement.product_id)
        )
    ).all()
    assert [(m.product_id, m.delta, m.order_id) for m in movements] == [
        (a, 3, order_id),
        (b, 2, order_id),
    ]


async def test_cancelling_a_pending_order_only_changes_its_status(
    client: AsyncClient,
    session: AsyncSession,
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    a = await _product(client, "A", 10)
    order_id = await insert_order(app_sessionmaker, [(a, 4)])  # PENDING: nothing was reserved

    response = await _cancel(client, order_id)

    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    product = (await client.get(f"/products/{a}")).json()
    assert (product["available_quantity"], product["version"]) == (10, 0)  # untouched
    assert (
        await session.scalars(
            select(StockMovement).where(StockMovement.reason == MovementReason.CANCELLATION)
        )
    ).all() == []


async def test_cancelling_twice_returns_409_and_gives_stock_back_only_once(
    client: AsyncClient,
) -> None:
    a = await _product(client, "A", 10)
    order_id = (await _order(client, (a, 4))).json()["id"]

    first = await _cancel(client, order_id)
    second = await _cancel(client, order_id)

    assert first.status_code == 200
    assert second.status_code == 409
    assert "CANCELLED" in second.json()["detail"]
    assert (await client.get(f"/products/{a}")).json()["available_quantity"] == 10


async def test_a_failed_order_cannot_be_cancelled(client: AsyncClient) -> None:
    a = await _product(client, "A", 1)
    failed = (await _order(client, (a, 5))).json()

    response = await _cancel(client, failed["order_id"])

    assert response.status_code == 409
    assert "FAILED" in response.json()["detail"]


async def test_cancelling_an_unknown_order_returns_404(client: AsyncClient) -> None:
    assert (await _cancel(client, 999)).status_code == 404


async def test_cancelled_stock_can_be_sold_again(client: AsyncClient) -> None:
    a = await _product(client, "A", 5)
    first = (await _order(client, (a, 5))).json()["id"]
    assert (await _order(client, (a, 1))).status_code == 409  # sold out

    await _cancel(client, first)
    again = await _order(client, (a, 5))

    assert again.status_code == 201


async def test_order_status_is_visible_after_cancellation(
    client: AsyncClient, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await _product(client, "A")
    order_id = await insert_order(app_sessionmaker, [(a, 1)], OrderStatus.PENDING)

    await _cancel(client, order_id)

    assert (await client.get(f"/orders/{order_id}")).json()["status"] == "CANCELLED"
