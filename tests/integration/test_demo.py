import asyncio
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.domain.models import Order, Product, StockMovement
from app.main import create_app
from tests.integration.conftest import TEST_DATABASE_URL


@pytest.fixture
async def demo_client() -> AsyncIterator[AsyncClient]:
    app = create_app(Settings(database_url=TEST_DATABASE_URL, enable_demo=True))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await app.state.engine.dispose()


async def _run(client: AsyncClient, strategy: str, stock: int = 5, orders: int = 20):
    return await client.post(
        "/demo/run", json={"strategy": strategy, "stock": stock, "orders": orders}
    )


async def _count(session: AsyncSession, model: type) -> int:
    await session.rollback()
    return await session.scalar(select(func.count()).select_from(model)) or 0


async def test_demo_is_disabled_by_default(client: AsyncClient) -> None:
    assert (await client.get("/demo")).status_code == 404
    assert (await _run(client, "pessimistic")).status_code == 404


async def test_the_page_is_served_when_enabled(demo_client: AsyncClient) -> None:
    response = await demo_client.get("/demo")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Concurrency demo" in response.text
    assert "/demo/run" in response.text
    for strategy in ("pessimistic", "optimistic", "atomic", "naive"):
        assert f'value="{strategy}"' in response.text  # every strategy is selectable


@pytest.mark.parametrize("strategy", ["pessimistic", "optimistic", "atomic"])
async def test_safe_strategies_sell_exactly_the_stock(
    demo_client: AsyncClient, strategy: str
) -> None:
    response = await _run(demo_client, strategy, stock=5, orders=20)

    assert response.status_code == 200
    body = response.json()
    assert (body["confirmed"], body["no_stock"], body["contention"], body["errors"]) == (
        5,
        15,
        0,
        0,
    )
    assert (body["final_stock"], body["ledger"], body["expected"]) == (0, 0, 0)
    assert body["invariant_ok"] is True
    assert body["oversold"] is False
    assert body["seconds"] > 0
    if strategy != "optimistic":
        assert body["retries"] == 0  # orders queue on the row lock instead of colliding


async def test_the_naive_strategy_oversells_and_breaks_the_invariant(
    demo_client: AsyncClient,
) -> None:
    body = (await _run(demo_client, "naive", stock=10, orders=80)).json()

    assert body["confirmed"] > 10  # more orders confirmed than units
    assert body["oversold"] is True
    assert body["invariant_ok"] is False  # the stock no longer matches what was sold


async def test_a_run_leaves_no_data_behind(demo_client: AsyncClient, session: AsyncSession) -> None:
    await _run(demo_client, "optimistic", stock=5, orders=20)

    assert await _count(session, Product) == 0
    assert await _count(session, Order) == 0
    assert await _count(session, StockMovement) == 0


async def test_a_run_does_not_touch_other_products(
    demo_client: AsyncClient, session: AsyncSession
) -> None:
    created = await demo_client.post(
        "/products", json={"sku": "KEEP", "name": "Keep", "price": "1.00", "initial_quantity": 7}
    )
    await _run(demo_client, "pessimistic", stock=5, orders=10)

    kept = (await demo_client.get(f"/products/{created.json()['id']}")).json()
    assert kept["available_quantity"] == 7
    assert await _count(session, Product) == 1


async def test_only_one_run_at_a_time(demo_client: AsyncClient) -> None:
    # The naive strategy sleeps inside every order, so the first run is still going when
    # the second request arrives.
    first, second = await asyncio.gather(
        _run(demo_client, "naive", stock=10, orders=30),
        _run(demo_client, "pessimistic", stock=10, orders=10),
    )

    assert sorted([first.status_code, second.status_code]) == [200, 409]
    loser = first if first.status_code == 409 else second
    assert "already in progress" in loser.json()["detail"]
    # The lock is released afterwards.
    assert (await _run(demo_client, "pessimistic", stock=5, orders=5)).status_code == 200


@pytest.mark.parametrize(
    "payload",
    [
        {"strategy": "bogus", "stock": 10, "orders": 10},
        {"strategy": "pessimistic", "stock": 10, "orders": 0},
        {"strategy": "pessimistic", "stock": 10, "orders": 151},
        {"strategy": "pessimistic", "stock": 0, "orders": 10},
        {"strategy": "pessimistic", "stock": 100_001, "orders": 10},
        {"stock": 10, "orders": 10},
    ],
)
async def test_invalid_requests_are_rejected(
    demo_client: AsyncClient, payload: dict[str, object]
) -> None:
    response = await demo_client.post("/demo/run", json=payload)

    assert response.status_code == 422
