from decimal import Decimal
from typing import Protocol


class PaymentGateway(Protocol):
    """Port for the payment provider.

    Both operations are keyed by the order id, and an implementation must be idempotent per
    order: charging or refunding the same order twice must not move the money twice. That is
    what makes it safe to call again after a failure whose outcome is unknown, for example a
    transaction that rolled back after the provider had already answered.

    `charge` raises PaymentFailedError on a decline, `refund` raises RefundFailedError.
    It is injected (not imported) so tests can swap in one that fails or records calls."""

    async def charge(self, order_id: int, amount: Decimal) -> None: ...

    async def refund(self, order_id: int, amount: Decimal) -> None: ...


class FakePaymentGateway:
    """Simulated provider used by the running app: every charge and refund succeeds."""

    async def charge(self, order_id: int, amount: Decimal) -> None:
        return None

    async def refund(self, order_id: int, amount: Decimal) -> None:
        return None
