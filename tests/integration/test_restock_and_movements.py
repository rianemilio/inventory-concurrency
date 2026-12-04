from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models import StockMovement


async def _product(client: AsyncClient, sku: str = "A", stock: int = 10) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": "10.00", "initial_quantity": stock}
    )
    return response.json()["id"]


async def test_restock_adds_stock_and_returns_the_updated_product(client: AsyncClient) -> None:
    a = await _product(client, stock=10)

    response = await client.post(f"/products/{a}/restock", json={"quantity": 15})

    assert response.status_code == 200
    body = response.json()
    assert (body["id"], body["available_quantity"], body["version"]) == (a, 25, 1)


async def test_restock_makes_a_sold_out_product_sellable_again(client: AsyncClient) -> None:
    a = await _product(client, stock=1)
    await client.post("/orders", json={"items": [{"product_id": a, "quantity": 1}]})
    sold_out = await client.post("/orders", json={"items": [{"product_id": a, "quantity": 1}]})
    assert sold_out.status_code == 409

    await client.post(f"/products/{a}/restock", json={"quantity": 3})
    again = await client.post("/orders", json={"items": [{"product_id": a, "quantity": 2}]})

    assert again.status_code == 201


async def test_restock_validates_the_quantity(client: AsyncClient, session: AsyncSession) -> None:
    a = await _product(client)

    for quantity in (0, -5):
        response = await client.post(f"/products/{a}/restock", json={"quantity": quantity})
        assert response.status_code == 422
    assert (await client.post(f"/products/{a}/restock", json={})).status_code == 422
    # Only the INITIAL movement exists: rejected requests wrote nothing.
    assert await session.scalar(select(func.count()).select_from(StockMovement)) == 1


async def test_restock_of_unknown_product_returns_404(client: AsyncClient) -> None:
    response = await client.post("/products/999/restock", json={"quantity": 1})

    assert response.status_code == 404


async def test_movements_list_the_whole_history_newest_first(client: AsyncClient) -> None:
    a = await _product(client, stock=10)
    order_id = (
        await client.post("/orders", json={"items": [{"product_id": a, "quantity": 4}]})
    ).json()["id"]
    await client.post(f"/products/{a}/restock", json={"quantity": 6})
    await client.post(f"/orders/{order_id}/cancel")

    response = await client.get(f"/products/{a}/movements")

    assert response.status_code == 200
    movements = response.json()
    assert [(m["reason"], m["delta"], m["order_id"]) for m in movements] == [
        ("CANCELLATION", 4, order_id),
        ("RESTOCK", 6, None),
        ("ORDER", -4, order_id),
        ("INITIAL", 10, None),
    ]
    # The ledger explains the stock exactly.
    stock = (await client.get(f"/products/{a}")).json()["available_quantity"]
    assert sum(m["delta"] for m in movements) == stock == 16


async def test_movements_only_include_the_requested_product(client: AsyncClient) -> None:
    a = await _product(client, "A", 5)
    await _product(client, "B", 7)

    movements = (await client.get(f"/products/{a}/movements")).json()

    assert [m["delta"] for m in movements] == [5]


async def test_movements_pagination(client: AsyncClient) -> None:
    a = await _product(client, stock=1)
    for quantity in (2, 3, 4):
        await client.post(f"/products/{a}/restock", json={"quantity": quantity})

    page = (await client.get(f"/products/{a}/movements", params={"limit": 2, "offset": 1})).json()

    assert [m["delta"] for m in page] == [3, 2]
    assert (await client.get(f"/products/{a}/movements", params={"limit": 0})).status_code == 422


async def test_movements_of_unknown_product_returns_404(client: AsyncClient) -> None:
    assert (await client.get("/products/999/movements")).status_code == 404
