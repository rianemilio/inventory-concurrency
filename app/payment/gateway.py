from decimal import Decimal
from typing import Protocol


class PaymentGateway(Protocol):
    """Port for the payment provider. Implementations raise PaymentFailedError on decline.

    It is injected (not imported) so tests can swap in one that fails or records calls."""

    async def charge(self, order_id: int, amount: Decimal) -> None: ...


class FakePaymentGateway:
    """Simulated provider used by the running app: every charge succeeds."""

    async def charge(self, order_id: int, amount: Decimal) -> None:
        return None
