"""A smaller end-to-end check: concurrent HTTP requests through the real FastAPI app."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import LockStrategy
from app.main import create_app
from tests.concurrency.conftest import concurrency_settings


@pytest.fixture(params=["pessimistic", "optimistic", "atomic"])
async def client(request: pytest.FixtureRequest) -> AsyncIterator[AsyncClient]:
    strategy: LockStrategy = request.param
    app = create_app(concurrency_settings(lock_strategy=strategy))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


async def test_concurrent_http_orders_never_oversell(client: AsyncClient) -> None:
    created = await client.post(
        "/products", json={"sku": "HOT", "name": "Hot", "price": "5.00", "initial_quantity": 5}
    )
    product_id = created.json()["id"]

    responses = await asyncio.gather(
        *[
            client.post("/orders", json={"items": [{"product_id": product_id, "quantity": 1}]})
            for _ in range(30)
        ]
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [201] * 5 + [409] * 25
    assert all(
        "Insufficient stock" in r.json()["reason"] for r in responses if r.status_code == 409
    )
    product = (await client.get(f"/products/{product_id}")).json()
    assert product["available_quantity"] == 0
