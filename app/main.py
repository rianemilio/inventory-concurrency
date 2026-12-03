from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health, products
from app.config import Settings
from app.db.session import build_engine, build_sessionmaker


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory. Tests pass their own Settings (e.g. the test database)."""
    settings = settings or Settings()
    # Creating the engine does not open connections; they are opened lazily.
    engine = build_engine(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="Estoque", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = build_sessionmaker(engine)
    app.include_router(health.router)
    app.include_router(products.router)
    return app
