from decimal import Decimal

from app.domain.errors import PaymentFailedError


class DecliningPaymentGateway:
    """Always declines. Used to prove that a payment failure rolls back the reservation."""

    async def charge(self, order_id: int, amount: Decimal) -> None:
        raise PaymentFailedError("card declined")


class RecordingPaymentGateway:
    """Succeeds and remembers every charge, to assert what the service asked for."""

    def __init__(self) -> None:
        self.charges: list[tuple[int, Decimal]] = []

    async def charge(self, order_id: int, amount: Decimal) -> None:
        self.charges.append((order_id, amount))
