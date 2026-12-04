from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import MovementReason
from app.domain.limits import MAX_INT32
from app.domain.models import RestockKey, StockMovement
from app.services.reaper import purge_idempotency_keys

REPLAYED = "idempotent-replayed"


async def _product(client: AsyncClient, sku: str = "A", stock: int = 10) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": "10.00", "initial_quantity": stock}
    )
    return response.json()["id"]


async def _restock(
    client: AsyncClient, product_id: int, quantity: int, key: str | None = None
) -> Response:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return await client.post(
        f"/products/{product_id}/restock", json={"quantity": quantity}, headers=headers
    )


async def _stock(client: AsyncClient, product_id: int) -> int:
    return (await client.get(f"/products/{product_id}")).json()["available_quantity"]


async def _count(session: AsyncSession, model: Any, *where: Any) -> int:
    await session.rollback()
    return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


async def test_repeating_a_restock_adds_the_stock_only_once(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=10)

    first = await _restock(client, a, 5, key="k-1")
    second = await _restock(client, a, 5, key="k-1")
    third = await _restock(client, a, 5, key="k-1")

    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 200)
    assert REPLAYED not in first.headers
    assert second.headers[REPLAYED] == third.headers[REPLAYED] == "true"
    assert await _stock(client, a) == 15  # 10 + 5, not 10 + 15
    assert await _count(session, StockMovement, StockMovement.reason == MovementReason.RESTOCK) == 1


async def test_without_a_key_every_restock_adds_stock(client: AsyncClient) -> None:
    a = await _product(client, stock=10)

    for _ in range(3):
        await _restock(client, a, 5)

    assert await _stock(client, a) == 25


async def test_different_keys_are_independent(client: AsyncClient) -> None:
    a = await _product(client, stock=10)

    await _restock(client, a, 5, key="k-1")
    await _restock(client, a, 5, key="k-2")

    assert await _stock(client, a) == 20


@pytest.mark.parametrize(("product_offset", "quantity"), [(0, 6), (1, 5)])
async def test_reusing_a_key_for_a_different_restock_is_422_and_changes_nothing(
    client: AsyncClient, product_offset: int, quantity: int
) -> None:
    a = await _product(client, "A", 10)
    b = await _product(client, "B", 10)
    await _restock(client, a, 5, key="k-1")

    response = await _restock(client, a + product_offset * (b - a), quantity, key="k-1")

    assert response.status_code == 422
    assert "different request" in response.json()["detail"]
    assert await _stock(client, a) == 15 and await _stock(client, b) == 10


async def test_a_replay_returns_the_product_as_it_is_now(client: AsyncClient) -> None:
    a = await _product(client, stock=10)
    await _restock(client, a, 5, key="k-1")  # stock 15
    await _restock(client, a, 3)  # stock 18, by another request

    replay = await _restock(client, a, 5, key="k-1")

    assert replay.headers[REPLAYED] == "true"
    assert replay.json()["available_quantity"] == 18  # current state, nothing added again
    assert await _stock(client, a) == 18


async def test_an_unknown_product_does_not_consume_the_key(client: AsyncClient) -> None:
    a = await _product(client, stock=10)

    missing = await _restock(client, 999, 5, key="k-1")
    later = await _restock(client, a, 5, key="k-1")  # the same key, now for a real product

    assert missing.status_code == 404
    assert later.status_code == 200
    assert REPLAYED not in later.headers  # a real first execution, not a 422 or a replay
    assert await _stock(client, a) == 15


async def test_a_restock_that_would_overflow_does_not_consume_the_key(
    client: AsyncClient,
) -> None:
    a = await _product(client, stock=5)

    too_much = await _restock(client, a, MAX_INT32, key="k-1")
    smaller = await _restock(client, a, 1, key="k-1")

    assert too_much.status_code == 409
    assert smaller.status_code == 200  # the failed attempt left no key behind
    assert REPLAYED not in smaller.headers
    assert await _stock(client, a) == 6


async def test_an_invalid_quantity_does_not_consume_the_key(client: AsyncClient) -> None:
    a = await _product(client, stock=10)

    invalid = await _restock(client, a, 0, key="k-1")
    valid = await _restock(client, a, 5, key="k-1")

    assert invalid.status_code == 422
    assert valid.status_code == 200
    assert REPLAYED not in valid.headers


@pytest.mark.parametrize("bad", ["", "x" * 129, "has space", "semi;colon", "a/b"])
async def test_a_malformed_key_is_422(client: AsyncClient, bad: str) -> None:
    a = await _product(client, stock=10)

    assert (await _restock(client, a, 5, key=bad)).status_code == 422
    assert await _stock(client, a) == 10


async def test_the_same_key_for_an_order_and_a_restock_does_not_collide(
    client: AsyncClient,
) -> None:
    """Keys are scoped to their endpoint: reusing a string across endpoints is harmless."""
    a = await _product(client, stock=10)

    order = await client.post(
        "/orders",
        json={"items": [{"product_id": a, "quantity": 2}]},
        headers={"Idempotency-Key": "shared"},
    )
    restock = await _restock(client, a, 5, key="shared")

    assert order.status_code == 201 and REPLAYED not in order.headers
    assert restock.status_code == 200 and REPLAYED not in restock.headers
    assert await _stock(client, a) == 13  # 10 - 2 + 5


async def test_restock_keys_are_forgotten_after_the_ttl(
    client: AsyncClient,
    app_sessionmaker: async_sessionmaker[AsyncSession],
    session: AsyncSession,
) -> None:
    a = await _product(client, stock=10)
    await _restock(client, a, 5, key="k-1")
    await session.execute(update(RestockKey).values(created_at=func.now() - timedelta(hours=25)))
    await session.commit()

    purged = await purge_idempotency_keys(app_sessionmaker, older_than=timedelta(hours=24))
    again = await _restock(client, a, 5, key="k-1")

    assert purged == 1
    assert REPLAYED not in again.headers  # forgotten: it is applied as a new restock
    assert await _stock(client, a) == 20


async def test_recent_restock_keys_survive_the_purge(
    client: AsyncClient, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await _product(client, stock=10)
    await _restock(client, a, 5, key="k-1")

    assert await purge_idempotency_keys(app_sessionmaker, older_than=timedelta(hours=24)) == 0
    assert (await _restock(client, a, 5, key="k-1")).headers[REPLAYED] == "true"
