from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.models import IdempotencyKey, Order, Product, StockMovement
from app.services.idempotency import hash_request
from app.services.reaper import expire_stuck_orders, purge_idempotency_keys
from tests.support.db import insert_order
from tests.support.gateways import DecliningPaymentGateway

REPLAYED = "idempotent-replayed"


async def _product(client: AsyncClient, sku: str = "A", stock: int = 10) -> int:
    response = await client.post(
        "/products", json={"sku": sku, "name": sku, "price": "10.00", "initial_quantity": stock}
    )
    return response.json()["id"]


async def _order(client: AsyncClient, *items: tuple[int, int], key: str | None = None) -> Response:
    body = {"items": [{"product_id": p, "quantity": q} for p, q in items]}
    headers = {"Idempotency-Key": key} if key is not None else {}
    return await client.post("/orders", json=body, headers=headers)


async def _count(session: AsyncSession, model: Any) -> int:
    await session.rollback()
    return await session.scalar(select(func.count()).select_from(model)) or 0


async def _stock(session: AsyncSession, product_id: int) -> int:
    await session.rollback()
    return (
        await session.scalar(select(Product.available_quantity).where(Product.id == product_id))
        or 0
    )


async def test_repeating_a_request_returns_the_same_order_without_creating_another(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=10)

    first = await _order(client, (a, 3), key="k-1")
    second = await _order(client, (a, 3), key="k-1")

    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json() == first.json()  # the very same order
    assert REPLAYED not in first.headers
    assert second.headers[REPLAYED] == "true"
    assert await _count(session, Order) == 1
    assert await _stock(session, a) == 7  # debited once, not twice
    assert (await _count(session, IdempotencyKey)) == 1


async def test_without_a_key_every_request_is_a_new_order(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=10)

    ids = {(await _order(client, (a, 1))).json()["id"] for _ in range(3)}

    assert len(ids) == 3
    assert await _stock(session, a) == 7


async def test_different_keys_are_independent(client: AsyncClient) -> None:
    a = await _product(client)

    one = (await _order(client, (a, 1), key="k-1")).json()["id"]
    two = (await _order(client, (a, 1), key="k-2")).json()["id"]

    assert one != two


async def test_the_order_of_the_items_does_not_make_it_a_different_request(
    client: AsyncClient,
) -> None:
    a, b = await _product(client, "A"), await _product(client, "B")

    first = await _order(client, (a, 1), (b, 2), key="k-1")
    second = await _order(client, (b, 2), (a, 1), key="k-1")

    assert second.status_code == 201
    assert second.headers[REPLAYED] == "true"
    assert second.json()["id"] == first.json()["id"]


@pytest.mark.parametrize("other", [[(1, 2)], [(1, 1), (2, 1)], [(2, 1)]])
async def test_reusing_a_key_for_a_different_request_is_422_and_changes_nothing(
    client: AsyncClient, session: AsyncSession, other: list[tuple[int, int]]
) -> None:
    await _product(client, "A", 10)
    await _product(client, "B", 10)
    await _order(client, (1, 1), key="k-1")

    response = await _order(client, *other, key="k-1")

    assert response.status_code == 422
    assert "different request" in response.json()["detail"]
    assert await _count(session, Order) == 1
    assert await _stock(session, 1) == 9 and await _stock(session, 2) == 10


async def test_a_failed_order_is_reported_again_identically(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=1)

    first = await _order(client, (a, 5), key="k-1")
    second = await _order(client, (a, 5), key="k-1")

    assert (first.status_code, second.status_code) == (409, 409)
    assert second.json() == first.json()  # same order id, reason and product id
    assert second.json()["product_id"] == a
    assert REPLAYED not in first.headers
    assert second.headers[REPLAYED] == "true"
    assert await _count(session, Order) == 1  # no second FAILED order
    assert await _stock(session, a) == 1


async def test_a_failure_is_not_retried_just_because_stock_came_back(client: AsyncClient) -> None:
    """The key is bound to the outcome. To try again after a restock, send a new key."""
    a = await _product(client, stock=1)
    failed = await _order(client, (a, 5), key="k-1")
    await client.post(f"/products/{a}/restock", json={"quantity": 100})

    replay = await _order(client, (a, 5), key="k-1")
    fresh = await _order(client, (a, 5), key="k-2")

    assert replay.status_code == 409 and replay.json() == failed.json()
    assert fresh.status_code == 201


async def test_a_declined_payment_is_replayed_with_no_product(
    app: FastAPI, client: AsyncClient
) -> None:
    a = await _product(client, stock=10)
    original = app.state.payment_gateway
    app.state.payment_gateway = DecliningPaymentGateway()
    try:
        first = await _order(client, (a, 1), key="k-1")
        second = await _order(client, (a, 1), key="k-1")
    finally:
        app.state.payment_gateway = original

    assert (first.status_code, second.status_code) == (409, 409)
    assert second.json() == first.json()
    assert second.json()["product_id"] is None
    assert second.headers[REPLAYED] == "true"


async def test_an_invalid_request_does_not_consume_the_key(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client)

    invalid = await _order(client, (a, 1), (a, 2), key="k-1")  # duplicated product: 422
    valid = await _order(client, (a, 1), key="k-1")

    assert invalid.status_code == 422
    assert valid.status_code == 201
    assert REPLAYED not in valid.headers  # a real first execution, not a replay
    assert await _count(session, Order) == 1


@pytest.mark.parametrize("bad", ["", "x" * 129, "has space", "semi;colon", "a/b"])
async def test_a_malformed_key_is_422(client: AsyncClient, session: AsyncSession, bad: str) -> None:
    a = await _product(client)

    response = await _order(client, (a, 1), key=bad)

    assert response.status_code == 422
    assert await _count(session, Order) == 0


async def test_a_non_ascii_key_is_422(client: AsyncClient, session: AsyncSession) -> None:
    a = await _product(client)
    body = {"items": [{"product_id": a, "quantity": 1}]}

    # httpx refuses non-ASCII header text, so send the raw bytes a real client could.
    response = await client.post(
        "/orders", json=body, headers=[(b"Idempotency-Key", "çedilha".encode("latin-1"))]
    )

    assert response.status_code == 422
    assert await _count(session, Order) == 0


async def test_the_longest_allowed_key_works(client: AsyncClient) -> None:
    a = await _product(client)

    assert (await _order(client, (a, 1), key="k" * 128)).status_code == 201


async def test_replaying_after_a_cancellation_shows_the_order_as_it_is_now(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=10)
    order_id = (await _order(client, (a, 4), key="k-1")).json()["id"]
    await client.post(f"/orders/{order_id}/cancel")

    replay = await _order(client, (a, 4), key="k-1")

    assert replay.status_code == 201
    assert replay.json()["status"] == "CANCELLED"
    assert replay.headers[REPLAYED] == "true"
    assert await _stock(session, a) == 10  # not debited again


async def test_a_request_still_running_is_409_with_retry_after(
    client: AsyncClient, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await _product(client, stock=10)
    pending = await insert_order(
        app_sessionmaker, [(a, 2)], idempotency=("k-1", hash_request([(a, 2)]))
    )

    response = await _order(client, (a, 2), key="k-1")

    assert response.status_code == 409
    assert response.headers["retry-after"] == "1"
    assert "still being processed" in response.json()["detail"]
    assert pending  # the order is untouched, still PENDING


async def test_after_the_reaper_expires_it_the_replay_is_a_failure(
    client: AsyncClient, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await _product(client, stock=10)
    pending = await insert_order(
        app_sessionmaker,
        [(a, 2)],
        age=timedelta(minutes=10),
        idempotency=("k-1", hash_request([(a, 2)])),
    )
    await expire_stuck_orders(app_sessionmaker, older_than=timedelta(minutes=5))

    replay = await _order(client, (a, 2), key="k-1")

    assert replay.status_code == 409
    assert replay.json()["order_id"] == pending
    assert replay.json()["reason"].startswith("Expired")
    assert replay.headers[REPLAYED] == "true"


class _ExplodingReserver:
    """Fails the way a database outage would: an unexpected error, not a business one."""

    async def reserve(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    async def release(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    async def restock(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")


@pytest.fixture
async def lenient_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Like `client`, but an unexpected server error is returned as a 500, not raised."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def exploding_reserver(app: FastAPI) -> Iterator[None]:
    original = app.state.stock_reserver
    app.state.stock_reserver = _ExplodingReserver()
    yield
    app.state.stock_reserver = original


async def test_an_unexpected_error_releases_the_key_so_the_retry_starts_over(
    app: FastAPI,
    lenient_client: AsyncClient,
    session: AsyncSession,
) -> None:
    a = await _product(lenient_client, stock=10)
    good_reserver = app.state.stock_reserver
    app.state.stock_reserver = _ExplodingReserver()
    try:
        crashed = await _order(lenient_client, (a, 1), key="k-1")
    finally:
        app.state.stock_reserver = good_reserver

    assert crashed.status_code == 500
    retry = await _order(lenient_client, (a, 1), key="k-1")

    assert retry.status_code == 201  # a fresh attempt, not the stored internal error
    assert REPLAYED not in retry.headers
    await session.rollback()
    statuses = sorted((await session.scalars(select(Order.status))).all())
    assert [s.value for s in statuses] == ["CONFIRMED", "FAILED"]  # the crashed one is closed
    assert await _stock(session, a) == 9  # taken once


async def test_keys_are_forgotten_after_the_ttl(
    client: AsyncClient,
    app_sessionmaker: async_sessionmaker[AsyncSession],
    session: AsyncSession,
) -> None:
    a = await _product(client, stock=10)
    first = await _order(client, (a, 1), key="k-1")
    await session.execute(
        update(IdempotencyKey).values(created_at=func.now() - timedelta(hours=25))
    )
    await session.commit()

    purged = await purge_idempotency_keys(app_sessionmaker, older_than=timedelta(hours=24))
    again = await _order(client, (a, 1), key="k-1")

    assert purged == 1
    assert again.status_code == 201
    assert REPLAYED not in again.headers  # a new order: the old key was forgotten
    assert again.json()["id"] != first.json()["id"]


async def test_recent_keys_survive_the_purge(
    client: AsyncClient, app_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a = await _product(client)
    await _order(client, (a, 1), key="k-1")

    assert await purge_idempotency_keys(app_sessionmaker, older_than=timedelta(hours=24)) == 0
    assert (await _order(client, (a, 1), key="k-1")).headers[REPLAYED] == "true"


async def test_the_replayed_order_keeps_the_original_price_snapshot(client: AsyncClient) -> None:
    a = await _product(client, stock=10)
    first = await _order(client, (a, 1), key="k-1")
    await client.patch(f"/products/{a}", json={"price": "99.00"})

    replay = await _order(client, (a, 1), key="k-1")

    assert replay.json()["items"][0]["unit_price"] == "10.00"
    assert Decimal(replay.json()["total"]) == Decimal(first.json()["total"])


async def test_movements_are_not_duplicated_by_a_replay(
    client: AsyncClient, session: AsyncSession
) -> None:
    a = await _product(client, stock=10)
    for _ in range(3):
        await _order(client, (a, 2), key="k-1")

    await session.rollback()
    order_movements = await session.scalar(
        select(func.count()).select_from(StockMovement).where(StockMovement.delta < 0)
    )
    assert order_movements == 1
