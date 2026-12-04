from decimal import Decimal

from app.domain.errors import PaymentFailedError, RefundFailedError


class DecliningPaymentGateway:
    """Always declines. Used to prove that a payment failure rolls back the reservation."""

    async def charge(self, order_id: int, amount: Decimal) -> None:
        raise PaymentFailedError("card declined")

    async def refund(self, order_id: int, amount: Decimal) -> None:
        raise RefundFailedError("refund declined")


class RecordingPaymentGateway:
    """Succeeds and remembers every charge and refund, to assert what the service asked for."""

    def __init__(self) -> None:
        self.charges: list[tuple[int, Decimal]] = []
        self.refunds: list[tuple[int, Decimal]] = []

    async def charge(self, order_id: int, amount: Decimal) -> None:
        self.charges.append((order_id, amount))

    async def refund(self, order_id: int, amount: Decimal) -> None:
        self.refunds.append((order_id, amount))


class RefundDownGateway(RecordingPaymentGateway):
    """Charges work, refunds fail: the provider is down when a customer cancels."""

    async def refund(self, order_id: int, amount: Decimal) -> None:
        raise RefundFailedError("provider unavailable")
