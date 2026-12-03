import os
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.main import create_app

# Integration tests run against a real PostgreSQL (never SQLite: lock behavior differs).
# Locally this is the `db_test` service from docker-compose (port 5433).
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://estoque:estoque@localhost:5433/estoque_test",
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/integration" in str(item.path):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    return Settings(database_url=TEST_DATABASE_URL)


@pytest.fixture(scope="session")
async def app(test_settings: Settings) -> AsyncIterator[FastAPI]:
    application = create_app(test_settings)
    yield application
    await application.state.engine.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture(autouse=True)
async def clean_database(app: FastAPI) -> None:
    """Every test starts from empty tables (ids restart too, so tests are order-independent)."""
    async with app.state.engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE stock_movements, order_items, orders, products RESTART IDENTITY CASCADE")
        )


@pytest.fixture
async def session(app: FastAPI) -> AsyncIterator[AsyncSession]:
    """A direct DB session, for asserting on rows the API does not expose."""
    async with app.state.sessionmaker() as s:
        yield s


@pytest.fixture
def app_sessionmaker(app: FastAPI) -> async_sessionmaker[AsyncSession]:
    """For tests that need extra, independent transactions next to `session`."""
    return app.state.sessionmaker
