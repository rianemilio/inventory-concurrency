from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings
from app.db.retry import RetryPolicy
from app.services.orders import OrderService
from app.services.stock import StockService


def _retry_policy(settings: Settings) -> RetryPolicy:
    return RetryPolicy(max_retries=settings.max_retries, base_delay_ms=settings.retry_base_delay_ms)


def get_order_service(request: Request) -> OrderService:
    """Built per request from app.state, so tests can swap the gateway or the reserver."""
    state = request.app.state
    return OrderService(
        sessionmaker=state.sessionmaker,
        gateway=state.payment_gateway,
        reserver=state.stock_reserver,
        retry_policy=_retry_policy(state.settings),
    )


def get_stock_service(request: Request) -> StockService:
    state = request.app.state
    return StockService(
        sessionmaker=state.sessionmaker,
        reserver=state.stock_reserver,
        retry_policy=_retry_policy(state.settings),
    )


OrderServiceDep = Annotated[OrderService, Depends(get_order_service)]
StockServiceDep = Annotated[StockService, Depends(get_stock_service)]
