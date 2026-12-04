from decimal import Decimal

import pytest

from app.domain.errors import PaymentFailedError, RefundFailedError
from app.payment.gateway import FakePaymentGateway
from tests.support.gateways import (
    DecliningPaymentGateway,
    RecordingPaymentGateway,
    RefundDownGateway,
)


async def test_fake_gateway_always_succeeds() -> None:
    await FakePaymentGateway().charge(1, Decimal("10.00"))


async def test_declining_gateway_raises_payment_failed() -> None:
    with pytest.raises(PaymentFailedError, match="card declined"):
        await DecliningPaymentGateway().charge(1, Decimal("10.00"))


async def test_recording_gateway_remembers_charges() -> None:
    gateway = RecordingPaymentGateway()

    await gateway.charge(3, Decimal("7.50"))

    assert gateway.charges == [(3, Decimal("7.50"))]


async def test_fake_gateway_refunds_succeed_too() -> None:
    await FakePaymentGateway().refund(1, Decimal("10.00"))


async def test_declining_gateway_also_refuses_refunds() -> None:
    with pytest.raises(RefundFailedError, match="refund declined"):
        await DecliningPaymentGateway().refund(1, Decimal("10.00"))


async def test_recording_gateway_remembers_charges_and_refunds_separately() -> None:
    gateway = RecordingPaymentGateway()

    await gateway.charge(3, Decimal("7.50"))
    await gateway.refund(3, Decimal("7.50"))

    assert gateway.charges == [(3, Decimal("7.50"))]
    assert gateway.refunds == [(3, Decimal("7.50"))]


async def test_refund_down_gateway_charges_but_cannot_refund() -> None:
    gateway = RefundDownGateway()

    await gateway.charge(1, Decimal("5.00"))
    with pytest.raises(RefundFailedError, match="provider unavailable"):
        await gateway.refund(1, Decimal("5.00"))

    assert gateway.charges == [(1, Decimal("5.00"))]
