from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.retry import RetryPolicy
from app.payment.gateway import PaymentGateway
from app.services.orders import OrderService
from app.services.stock import StockService
from app.stock.base import StockReserver


def get_sessionmaker(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.sessionmaker


def get_order_service(request: Request) -> OrderService:
    """Built per request from app.state, so tests can swap the gateway or the reserver."""
    state = request.app.state
    settings: Settings = state.settings
    return OrderService(
        sessionmaker=state.sessionmaker,
        gateway=state.payment_gateway,
        reserver=state.stock_reserver,
        retry_policy=RetryPolicy(
            max_retries=settings.max_retries, base_delay_ms=settings.retry_base_delay_ms
        ),
    )


def get_stock_service(request: Request) -> StockService:
    state = request.app.state
    settings: Settings = state.settings
    return StockService(
        sessionmaker=state.sessionmaker,
        reserver=state.stock_reserver,
        retry_policy=RetryPolicy(
            max_retries=settings.max_retries, base_delay_ms=settings.retry_base_delay_ms
        ),
    )


def get_payment_gateway(request: Request) -> PaymentGateway:
    return request.app.state.payment_gateway


def get_stock_reserver(request: Request) -> StockReserver:
    return request.app.state.stock_reserver


SessionmakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]
OrderServiceDep = Annotated[OrderService, Depends(get_order_service)]
StockServiceDep = Annotated[StockService, Depends(get_stock_service)]
