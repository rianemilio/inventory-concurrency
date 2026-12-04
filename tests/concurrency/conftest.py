from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.session import build_engine, build_sessionmaker
from tests.integration.conftest import TEST_DATABASE_URL
from tests.support.db import truncate_all

# One real connection per concurrent order, otherwise "simultaneous" orders would just
# queue in the pool and the race would never happen. db_test allows 200 connections.
POOL_SIZE = 120


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/concurrency" in str(item.path):
            item.add_marker(pytest.mark.integration)
            item.add_marker(pytest.mark.concurrency)


def concurrency_settings(**overrides: object) -> Settings:
    return Settings.model_validate(
        {
            "database_url": TEST_DATABASE_URL,
            "db_pool_size": POOL_SIZE,
            "db_max_overflow": 0,
            **overrides,
        }
    )


@pytest.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    built = build_engine(concurrency_settings())
    yield built
    await built.dispose()


@pytest.fixture(scope="session")
def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_sessionmaker(engine)


@pytest.fixture(autouse=True)
async def clean_database(engine: AsyncEngine) -> None:
    await truncate_all(engine)
