from decimal import Decimal

import pytest

from app.domain.errors import PaymentFailedError
from app.payment.gateway import FakePaymentGateway
from tests.support.gateways import DecliningPaymentGateway, RecordingPaymentGateway


async def test_fake_gateway_always_succeeds() -> None:
    await FakePaymentGateway().charge(1, Decimal("10.00"))


async def test_declining_gateway_raises_payment_failed() -> None:
    with pytest.raises(PaymentFailedError, match="card declined"):
        await DecliningPaymentGateway().charge(1, Decimal("10.00"))


async def test_recording_gateway_remembers_charges() -> None:
    gateway = RecordingPaymentGateway()

    await gateway.charge(3, Decimal("7.50"))

    assert gateway.charges == [(3, Decimal("7.50"))]
