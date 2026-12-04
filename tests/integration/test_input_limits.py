"""Values the database cannot hold must be rejected at the edge, never reach it as a 500.

Found by throwing odd inputs at the running API: ids past BIGINT, quantities past INTEGER,
NUL characters in text and a restock whose sum overflows all used to return 500.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import LockStrategy, Settings
from app.domain.limits import MAX_BIGINT, MAX_INT32
from app.main import create_app
from tests.integration.conftest import TEST_DATABASE_URL

PAST_BIGINT = MAX_BIGINT + 1
PAST_INT32 = MAX_INT32 + 1


async def _product(client: AsyncClient, sku: str = "A", stock: int = 5) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": "1.00", "initial_quantity": stock}
    )
    return response.json()["id"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/products/{PAST_BIGINT}"),
        ("GET", f"/products/{10**20}"),
        ("GET", "/products/0"),
        ("GET", "/products/-1"),
        ("PATCH", f"/products/{PAST_BIGINT}"),
        ("DELETE", f"/products/{PAST_BIGINT}"),
        ("POST", f"/products/{PAST_BIGINT}/restock"),
        ("GET", f"/products/{PAST_BIGINT}/movements"),
        ("GET", f"/orders/{PAST_BIGINT}"),
        ("POST", f"/orders/{PAST_BIGINT}/cancel"),
        ("GET", f"/products?offset={PAST_BIGINT}"),
        ("GET", "/products?offset=-1"),
    ],
)
async def test_out_of_range_ids_and_offsets_are_422(
    client: AsyncClient, method: str, path: str
) -> None:
    body: dict[str, Any] = {"quantity": 1} if path.endswith("/restock") else {}

    response = await client.request(method, path, json=body or None)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        {"initial_quantity": PAST_INT32},
        {"initial_quantity": 10**20},
        {"initial_quantity": True},  # a bool is not a quantity
        {"initial_quantity": "5"},  # nor is a string
        {"sku": "A\u0000B"},
        {"name": "x\u0000"},
    ],
)
async def test_invalid_product_fields_are_422(client: AsyncClient, payload: dict[str, Any]) -> None:
    body = {"sku": "A", "name": "A", "price": "1.00", **payload}

    assert (await client.post("/products", json=body)).status_code == 422


async def test_a_lone_surrogate_in_text_is_422(client: AsyncClient) -> None:
    raw = '{"sku": "a\\ud800", "name": "n", "price": "1"}'  # valid JSON, not encodable as UTF-8

    response = await client.post(
        "/products", content=raw, headers={"content-type": "application/json"}
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    "item",
    [
        {"product_id": PAST_BIGINT, "quantity": 1},
        {"product_id": 0, "quantity": 1},
        {"product_id": 1, "quantity": PAST_INT32},
        {"product_id": 1, "quantity": 10**20},
        {"product_id": 1, "quantity": True},
        {"product_id": True, "quantity": 1},
    ],
)
async def test_invalid_order_items_are_422(client: AsyncClient, item: dict[str, Any]) -> None:
    response = await client.post("/orders", json={"items": [item]})

    assert response.status_code == 422


@pytest.mark.parametrize("quantity", [PAST_INT32, 10**20, 0, -1, True, "5"])
async def test_invalid_restock_quantities_are_422(client: AsyncClient, quantity: Any) -> None:
    product_id = await _product(client)

    response = await client.post(f"/products/{product_id}/restock", json={"quantity": quantity})

    assert response.status_code == 422
    assert (await client.get(f"/products/{product_id}")).json()["available_quantity"] == 5


async def test_the_largest_valid_values_still_work(client: AsyncClient) -> None:
    # Bounds are inclusive: the limits themselves are valid, not 422 and not 500.
    assert (await client.get(f"/products/{MAX_BIGINT}")).status_code == 404
    assert (await client.get(f"/orders/{MAX_BIGINT}")).status_code == 404
    assert (await client.get("/products", params={"offset": MAX_BIGINT})).json() == []
    created = await client.post(
        "/products",
        json={"sku": "BIG", "name": "big", "price": "1", "initial_quantity": MAX_INT32},
    )
    assert created.status_code == 201
    assert created.json()["available_quantity"] == MAX_INT32


async def test_ordering_the_maximum_quantity_is_a_business_failure_not_an_error(
    client: AsyncClient,
) -> None:
    product_id = await _product(client, stock=5)

    response = await client.post(
        "/orders", json={"items": [{"product_id": product_id, "quantity": MAX_INT32}]}
    )

    assert response.status_code == 409  # insufficient stock, recorded as FAILED
    assert "Insufficient stock" in response.json()["reason"]


async def test_unicode_text_is_stored_as_is(client: AsyncClient) -> None:
    response = await client.post(
        "/products", json={"sku": "ÇÃO-✓", "name": "caneca 🍵", "price": "1"}
    )

    assert response.status_code == 201
    assert (response.json()["sku"], response.json()["name"]) == ("ÇÃO-✓", "caneca 🍵")


@pytest.fixture(params=["pessimistic", "optimistic", "atomic"])
async def strategy_client(request: pytest.FixtureRequest) -> AsyncIterator[AsyncClient]:
    strategy: LockStrategy = request.param
    app = create_app(Settings(database_url=TEST_DATABASE_URL, lock_strategy=strategy))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


async def test_a_restock_that_would_overflow_the_column_is_409_and_changes_nothing(
    strategy_client: AsyncClient,
) -> None:
    """The sum cannot be validated at the edge: it depends on the current stock."""
    product_id = await _product(strategy_client, stock=5)

    response = await strategy_client.post(
        f"/products/{product_id}/restock", json={"quantity": MAX_INT32}
    )

    assert response.status_code == 409
    assert "maximum quantity" in response.json()["detail"]
    product = (await strategy_client.get(f"/products/{product_id}")).json()
    assert (product["available_quantity"], product["version"]) == (5, 0)
    movements = (await strategy_client.get(f"/products/{product_id}/movements")).json()
    assert [m["reason"] for m in movements] == ["INITIAL"]  # no RESTOCK was written
