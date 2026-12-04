"""Many simultaneous requests with the same Idempotency-Key must create exactly one order."""

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy
from app.db.retry import RetryPolicy
from app.domain.errors import OrderFailedError, RequestInProgressError
from app.domain.models import IdempotencyKey, Order, StockMovement
from app.payment.gateway import FakePaymentGateway
from app.services.orders import OrderDetails, OrderLine, OrderService
from app.stock import build_reserver
from tests.support.db import seed_product, stock_report

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]


def _service(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> OrderService:
    return OrderService(
        sessionmaker,
        FakePaymentGateway(),
        build_reserver(strategy),
        RetryPolicy(max_retries=20, base_delay_ms=5),
    )


async def _count(sessionmaker: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def _fire(
    service: OrderService, lines: list[OrderLine], key: str, times: int
) -> list[object]:
    async with asyncio.timeout(60):
        return await asyncio.gather(
            *(service.place_order(lines, idempotency_key=key) for _ in range(times)),
            return_exceptions=True,
        )


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_thirty_identical_requests_create_exactly_one_order(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    product = await seed_product(sessionmaker, "A", stock=10)

    results = await _fire(_service(sessionmaker, strategy), [OrderLine(product, 3)], "k-1", 30)

    fresh = [r for r in results if isinstance(r, OrderDetails) and not r.replayed]
    assert len(fresh) == 1  # one request did the work
    for result in results:  # everyone else replayed it, or was told it is still running
        assert isinstance(result, OrderDetails | RequestInProgressError), result
        if isinstance(result, OrderDetails):
            assert result.order.id == fresh[0].order.id  # the same order, not a lookalike
    assert await _count(sessionmaker, Order) == 1
    assert await _count(sessionmaker, IdempotencyKey) == 1
    assert await _count(sessionmaker, StockMovement) == 2  # INITIAL and a single ORDER
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected == 7  # debited once


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_a_failure_is_also_created_once_and_reported_to_everyone(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    product = await seed_product(sessionmaker, "A", stock=1)

    results = await _fire(_service(sessionmaker, strategy), [OrderLine(product, 5)], "k-1", 30)

    failures = [r for r in results if isinstance(r, OrderFailedError)]
    assert len(failures) + sum(isinstance(r, RequestInProgressError) for r in results) == 30
    assert sum(not f.replayed for f in failures) == 1  # exactly one real failure
    assert {f.order_id for f in failures} == {failures[0].order_id}  # all about the same order
    assert all(f.product_id == product for f in failures)
    assert await _count(sessionmaker, Order) == 1  # not 30 FAILED orders
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_replays_after_completion_all_return_the_same_order(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    product = await seed_product(sessionmaker, "A", stock=10)
    service = _service(sessionmaker, strategy)
    first = await service.place_order([OrderLine(product, 2)], idempotency_key="k-1")

    results = await _fire(service, [OrderLine(product, 2)], "k-1", 40)

    assert all(isinstance(r, OrderDetails) and r.replayed for r in results)
    assert {r.order.id for r in results if isinstance(r, OrderDetails)} == {first.order.id}
    assert await _count(sessionmaker, Order) == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_each_key_gets_its_own_order_even_when_every_key_is_repeated(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """50 keys sent twice each, all at once: 50 orders, 50 units sold, nothing doubled."""
    product = await seed_product(sessionmaker, "A", stock=50)
    service = _service(sessionmaker, strategy)

    async with asyncio.timeout(90):
        results = await asyncio.gather(
            *(
                service.place_order([OrderLine(product, 1)], idempotency_key=f"key-{n}")
                for n in range(50)
                for _ in range(2)
            ),
            return_exceptions=True,
        )

    for result in results:
        assert isinstance(result, OrderDetails | RequestInProgressError), result
    assert await _count(sessionmaker, Order) == 50
    assert await _count(sessionmaker, IdempotencyKey) == 50
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected == 0  # 50 units, each sold once
