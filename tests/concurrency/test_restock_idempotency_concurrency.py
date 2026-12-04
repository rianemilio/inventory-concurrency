"""Simultaneous restocks with the same Idempotency-Key must add the stock exactly once."""

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import LockStrategy
from app.db.retry import RetryPolicy
from app.domain.enums import MovementReason
from app.domain.errors import IdempotencyKeyReusedError
from app.domain.models import RestockKey, StockMovement
from app.services.stock import Restocked, StockService
from app.stock import build_reserver
from tests.support.db import seed_product, stock_report

STRATEGIES: list[LockStrategy] = ["pessimistic", "optimistic", "atomic"]


def _service(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> StockService:
    return StockService(
        sessionmaker, build_reserver(strategy), RetryPolicy(max_retries=20, base_delay_ms=5)
    )


async def _count(sessionmaker: async_sessionmaker[AsyncSession], model: Any, *where: Any) -> int:
    async with sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_thirty_identical_restocks_add_the_stock_exactly_once(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    product = await seed_product(sessionmaker, "A", stock=10)
    service = _service(sessionmaker, strategy)

    async with asyncio.timeout(60):
        results = await asyncio.gather(
            *(service.restock(product, 5, idempotency_key="k-1") for _ in range(30)),
            return_exceptions=True,
        )

    assert all(isinstance(r, Restocked) for r in results), results
    restocked = [r for r in results if isinstance(r, Restocked)]
    assert sum(not r.replayed for r in restocked) == 1  # one request did the work
    assert await _count(sessionmaker, RestockKey) == 1
    assert (
        await _count(sessionmaker, StockMovement, StockMovement.reason == MovementReason.RESTOCK)
        == 1
    )
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected == 15  # 10 + 5, once


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_each_key_applies_once_even_when_every_key_is_repeated(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    product = await seed_product(sessionmaker, "A", stock=0)
    service = _service(sessionmaker, strategy)

    async with asyncio.timeout(90):
        results = await asyncio.gather(
            *(
                service.restock(product, 2, idempotency_key=f"key-{n}")
                for n in range(50)
                for _ in range(2)
            ),
            return_exceptions=True,
        )

    assert all(isinstance(r, Restocked) for r in results), results
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected == 100  # 50 keys x 2 units


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_one_key_used_for_different_quantities_applies_only_the_winner(
    sessionmaker: async_sessionmaker[AsyncSession], strategy: LockStrategy
) -> None:
    """The key is a promise about one specific request. Whoever claims it first wins; the
    others asked for something else under the same key and are refused."""
    product = await seed_product(sessionmaker, "A", stock=0)
    service = _service(sessionmaker, strategy)

    async with asyncio.timeout(60):
        results = await asyncio.gather(
            *(
                service.restock(product, quantity, idempotency_key="k-1")
                for quantity in range(1, 21)
            ),
            return_exceptions=True,
        )

    applied = [r for r in results if isinstance(r, Restocked) and not r.replayed]
    assert len(applied) == 1
    assert all(isinstance(r, Restocked | IdempotencyKeyReusedError) for r in results), results
    report = await stock_report(sessionmaker, product)
    assert report.stock == report.ledger == report.expected  # one quantity, not a sum
    assert 1 <= report.stock <= 20
