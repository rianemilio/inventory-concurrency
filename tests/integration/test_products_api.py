import asyncio
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MovementReason
from app.domain.models import StockMovement


async def _create(client: AsyncClient, sku: str = "SKU-1", **overrides: Any) -> Response:
    body: dict[str, Any] = {"sku": sku, "name": "Widget", "price": "19.90", **overrides}
    return await client.post("/products", json=body)


async def test_create_product_returns_201_with_defaults(client: AsyncClient) -> None:
    response = await _create(client, initial_quantity=7)

    assert response.status_code == 201
    assert response.json() == {
        "id": 1,
        "sku": "SKU-1",
        "name": "Widget",
        "price": "19.90",
        "available_quantity": 7,
        "version": 0,
        "active": True,
    }


async def test_create_with_stock_records_initial_movement(
    client: AsyncClient, session: AsyncSession
) -> None:
    product_id = (await _create(client, initial_quantity=7)).json()["id"]

    movements = (await session.scalars(select(StockMovement))).all()

    assert len(movements) == 1
    assert movements[0].product_id == product_id
    assert movements[0].delta == 7
    assert movements[0].reason == MovementReason.INITIAL
    assert movements[0].order_id is None


async def test_create_without_stock_records_no_movement(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _create(client)

    assert await session.scalar(select(func.count()).select_from(StockMovement)) == 0


async def test_duplicate_sku_returns_409_and_keeps_first_product(client: AsyncClient) -> None:
    await _create(client, initial_quantity=3)

    response = await _create(client, name="Other", initial_quantity=9)

    assert response.status_code == 409
    assert "SKU-1" in response.json()["detail"]
    products = (await client.get("/products")).json()
    assert [(p["name"], p["available_quantity"]) for p in products] == [("Widget", 3)]


async def test_concurrent_creation_of_same_sku_creates_exactly_one(client: AsyncClient) -> None:
    responses = await asyncio.gather(*[_create(client, initial_quantity=1) for _ in range(10)])

    assert sorted(r.status_code for r in responses) == [201] + [409] * 9


async def test_invalid_payload_returns_422(client: AsyncClient) -> None:
    assert (await _create(client, price="-1")).status_code == 422
    assert (await _create(client, initial_quantity=-5)).status_code == 422
    assert (await client.post("/products", json={"sku": "X"})).status_code == 422


async def test_get_product(client: AsyncClient) -> None:
    created = (await _create(client)).json()

    response = await client.get(f"/products/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


async def test_get_unknown_product_returns_404(client: AsyncClient) -> None:
    response = await client.get("/products/999")

    assert response.status_code == 404


async def test_list_hides_inactive_by_default(client: AsyncClient) -> None:
    await _create(client, "A")
    inactive_id = (await _create(client, "B")).json()["id"]
    await client.delete(f"/products/{inactive_id}")

    default = (await client.get("/products")).json()
    everything = (await client.get("/products", params={"include_inactive": True})).json()

    assert [p["sku"] for p in default] == ["A"]
    assert [p["sku"] for p in everything] == ["A", "B"]


async def test_list_pagination(client: AsyncClient) -> None:
    for i in range(5):
        await _create(client, f"P{i}")

    page = (await client.get("/products", params={"limit": 2, "offset": 2})).json()

    assert [p["sku"] for p in page] == ["P2", "P3"]
    assert (await client.get("/products", params={"limit": 0})).status_code == 422


async def test_patch_updates_name_and_price_only(client: AsyncClient) -> None:
    product_id = (await _create(client, initial_quantity=4)).json()["id"]

    response = await client.patch(
        f"/products/{product_id}", json={"name": "Renamed", "price": "5.50"}
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["name"], body["price"]) == ("Renamed", "5.50")
    assert (body["available_quantity"], body["version"]) == (4, 0)


async def test_patch_rejects_stock_changes(client: AsyncClient) -> None:
    product_id = (await _create(client, initial_quantity=4)).json()["id"]

    response = await client.patch(f"/products/{product_id}", json={"available_quantity": 99})

    assert response.status_code == 422
    assert (await client.get(f"/products/{product_id}")).json()["available_quantity"] == 4


async def test_patch_unknown_product_returns_404(client: AsyncClient) -> None:
    response = await client.patch("/products/999", json={"name": "x"})

    assert response.status_code == 404


async def test_delete_is_a_soft_delete(client: AsyncClient) -> None:
    product_id = (await _create(client, initial_quantity=2)).json()["id"]

    response = await client.delete(f"/products/{product_id}")

    assert response.status_code == 204
    fetched = (await client.get(f"/products/{product_id}")).json()
    assert fetched["active"] is False
    assert fetched["available_quantity"] == 2  # data and stock are preserved


async def test_delete_is_idempotent_and_404_for_unknown(client: AsyncClient) -> None:
    product_id = (await _create(client)).json()["id"]

    assert (await client.delete(f"/products/{product_id}")).status_code == 204
    assert (await client.delete(f"/products/{product_id}")).status_code == 204
    assert (await client.delete("/products/999")).status_code == 404


async def test_inactive_product_can_be_reactivated(client: AsyncClient) -> None:
    product_id = (await _create(client)).json()["id"]
    await client.delete(f"/products/{product_id}")

    response = await client.patch(f"/products/{product_id}", json={"active": True})

    assert response.json()["active"] is True
    assert len((await client.get("/products")).json()) == 1
