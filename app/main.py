import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI

from app.api import health, orders, products
from app.api.errors import register_exception_handlers
from app.api.middleware import register_middleware
from app.config import Settings
from app.db.session import build_engine, build_sessionmaker
from app.demo import router as demo
from app.logging import configure_logging
from app.payment.gateway import FakePaymentGateway, PaymentGateway
from app.services.reaper import run_reaper
from app.stock import StockReserver, build_reserver


def create_app(
    settings: Settings | None = None,
    payment_gateway: PaymentGateway | None = None,
    stock_reserver: StockReserver | None = None,
) -> FastAPI:
    """Application factory. Tests pass their own Settings (e.g. the test database)
    and, when needed, a payment gateway that fails or records calls."""
    settings = settings or Settings()
    configure_logging(settings.log_level, settings.log_format)
    # Creating the engine does not open connections; they are opened lazily.
    engine = build_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        stop_reaper = asyncio.Event()
        app.state.reaper_task = None
        if settings.reaper_enabled:
            app.state.reaper_task = asyncio.create_task(
                run_reaper(
                    app.state.sessionmaker,
                    interval=settings.reaper_interval_seconds,
                    pending_timeout=timedelta(seconds=settings.pending_timeout_seconds),
                    key_ttl=timedelta(hours=settings.idempotency_ttl_hours),
                    stop=stop_reaper,
                )
            )
        yield
        stop_reaper.set()  # wakes the reaper at once; it finishes the pass it is in
        if app.state.reaper_task is not None:
            await app.state.reaper_task
        await engine.dispose()

    app = FastAPI(title="Estoque", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = build_sessionmaker(engine)
    app.state.payment_gateway = payment_gateway or FakePaymentGateway()
    app.state.stock_reserver = stock_reserver or build_reserver(settings.lock_strategy)
    register_exception_handlers(app)
    register_middleware(app)
    app.include_router(health.router)
    app.include_router(products.router)
    app.include_router(orders.router)
    if settings.enable_demo:
        app.state.demo_lock = asyncio.Lock()
        app.include_router(demo.router)
        logging.getLogger(__name__).warning("demo endpoints enabled at /demo")
    return app
