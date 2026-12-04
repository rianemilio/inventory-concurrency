import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.services.reaper as reaper_module
from app.config import Settings
from app.domain.enums import OrderStatus
from app.domain.models import Order
from app.main import create_app
from app.services.reaper import run_reaper
from tests.integration.conftest import TEST_DATABASE_URL
from tests.support.db import insert_order, seed_product

TIMEOUT = timedelta(minutes=5)


async def _status(sessionmaker: async_sessionmaker[AsyncSession], order_id: int) -> OrderStatus:
    async with sessionmaker() as session:
        order = await session.get(Order, order_id)
        assert order is not None
        return order.status


async def _eventually(check: Callable[[], Awaitable[bool]], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        # Polling is the only way here: what we wait for is a row changing in the database.
        while not await check():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def _stuck_order(sessionmaker: async_sessionmaker[AsyncSession], sku: str) -> int:
    product = await seed_product(sessionmaker, sku, stock=10)
    return await insert_order(sessionmaker, [(product, 1)], age=timedelta(minutes=10))


async def test_the_loop_expires_orders_on_every_pass_until_it_is_stopped(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_reaper(app_sessionmaker, interval=0.05, pending_timeout=TIMEOUT, stop=stop)
    )

    first = await _stuck_order(app_sessionmaker, "A")
    await _eventually(lambda: _is_failed(app_sessionmaker, first))
    second = await _stuck_order(app_sessionmaker, "B")  # appears while it is already running
    await _eventually(lambda: _is_failed(app_sessionmaker, second))

    stop.set()
    await asyncio.wait_for(task, 2)


async def _is_failed(sessionmaker: async_sessionmaker[AsyncSession], order_id: int) -> bool:
    return await _status(sessionmaker, order_id) == OrderStatus.FAILED


async def test_stopping_wakes_the_loop_instead_of_waiting_for_the_interval(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_reaper(app_sessionmaker, interval=3600, pending_timeout=TIMEOUT, stop=stop)
    )
    await asyncio.sleep(0.2)  # now it is sleeping for an hour

    stop.set()

    await asyncio.wait_for(task, 2)  # not an hour


async def test_a_failed_pass_is_logged_and_the_loop_keeps_going(
    app_sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = reaper_module.expire_stuck_orders
    calls = 0

    async def flaky(*args: object, **kwargs: object) -> list[int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database briefly unreachable")
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(reaper_module, "expire_stuck_orders", flaky)
    caplog.set_level(logging.INFO, logger="app")
    order_id = await _stuck_order(app_sessionmaker, "A")
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_reaper(app_sessionmaker, interval=0.05, pending_timeout=TIMEOUT, stop=stop)
    )

    await _eventually(lambda: _is_failed(app_sessionmaker, order_id))  # recovered after the error

    stop.set()
    await asyncio.wait_for(task, 2)
    assert any(r.getMessage() == "reaper pass failed" for r in caplog.records)


async def test_the_app_runs_the_reaper_for_as_long_as_it_lives(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    app = create_app(
        Settings(
            database_url=TEST_DATABASE_URL,
            reaper_interval_seconds=0.05,
            pending_timeout_seconds=300,
        )
    )
    order_id = await _stuck_order(app_sessionmaker, "A")

    async with app.router.lifespan_context(app):
        await _eventually(lambda: _is_failed(app_sessionmaker, order_id))
        assert not app.state.reaper_task.done()

    assert app.state.reaper_task.done()  # stopped cleanly at shutdown


async def test_the_reaper_can_be_turned_off(
    app_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    app = create_app(
        Settings(database_url=TEST_DATABASE_URL, reaper_enabled=False, reaper_interval_seconds=0.05)
    )
    order_id = await _stuck_order(app_sessionmaker, "A")

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.3)
        assert app.state.reaper_task is None

    assert await _status(app_sessionmaker, order_id) == OrderStatus.PENDING


@pytest.mark.parametrize("field", ["reaper_interval_seconds", "pending_timeout_seconds"])
@pytest.mark.parametrize("value", [0, -5])
def test_the_timings_must_be_positive(field: str, value: float) -> None:
    with pytest.raises(ValueError):
        Settings.model_validate({field: value})
