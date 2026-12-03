from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.payment.gateway import PaymentGateway


def get_sessionmaker(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.sessionmaker


def get_payment_gateway(request: Request) -> PaymentGateway:
    # Read from app.state on every request so tests can swap the gateway.
    return request.app.state.payment_gateway


SessionmakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]
PaymentGatewayDep = Annotated[PaymentGateway, Depends(get_payment_gateway)]
