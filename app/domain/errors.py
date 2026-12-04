class DomainError(Exception):
    """Base class for business-rule violations (mapped to HTTP errors in the API layer)."""


class ProductNotFoundError(DomainError):
    def __init__(self, product_id: int) -> None:
        super().__init__(f"Product {product_id} not found")
        self.product_id = product_id


class DuplicateSkuError(DomainError):
    def __init__(self, sku: str) -> None:
        super().__init__(f"A product with SKU '{sku}' already exists")
        self.sku = sku


class InvalidOrderError(DomainError):
    """The request itself is wrong (duplicates, unknown/inactive product, bad quantity).
    Detected before anything is written."""


class OrderNotFoundError(DomainError):
    def __init__(self, order_id: int) -> None:
        super().__init__(f"Order {order_id} not found")
        self.order_id = order_id


class OrderNotPendingError(DomainError):
    """Tx2 found the order in a state other than PENDING (e.g. cancelled in the meantime)."""

    def __init__(self, order_id: int, status: str | None) -> None:
        super().__init__(f"Order {order_id} is not pending (status: {status})")
        self.order_id = order_id
        self.status = status


class InsufficientStockError(DomainError):
    def __init__(self, product_id: int, requested: int, available: int) -> None:
        super().__init__(
            f"Insufficient stock for product {product_id}: "
            f"requested {requested}, available {available}"
        )
        self.product_id = product_id
        self.requested = requested
        self.available = available


class PaymentFailedError(DomainError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"Payment failed: {reason}")
        self.reason = reason


class OrderFailedError(DomainError):
    """Raised after the order was recorded as FAILED (Tx3). Carries what the client needs."""

    def __init__(
        self,
        order_id: int,
        reason: str,
        product_id: int | None = None,
        *,
        replayed: bool = False,
    ) -> None:
        super().__init__(reason)
        self.order_id = order_id
        self.reason = reason
        self.product_id = product_id
        self.replayed = replayed  # the answer to a repeated Idempotency-Key, not a new failure


class OptimisticConflictError(DomainError):
    """The optimistic UPDATE matched no row because another transaction changed the product
    first, although stock is still enough. Retryable; if retries run out, the order FAILS."""

    def __init__(self, product_id: int) -> None:
        super().__init__(f"Concurrent update on product {product_id}")
        self.product_id = product_id


class OrderNotCancellableError(DomainError):
    """Only PENDING and CONFIRMED orders can be cancelled; CANCELLED and FAILED are final."""

    def __init__(self, order_id: int, status: str) -> None:
        super().__init__(f"Order {order_id} cannot be cancelled (status: {status})")
        self.order_id = order_id
        self.status = status


class StockLimitExceededError(DomainError):
    """Adding stock would overflow the INTEGER column that holds it."""

    def __init__(self, product_id: int) -> None:
        super().__init__(
            f"Stock for product {product_id} would exceed the maximum quantity a product can hold"
        )
        self.product_id = product_id


class IdempotencyKeyReusedError(DomainError):
    """The Idempotency-Key was already used for a request with different content."""

    def __init__(self) -> None:
        super().__init__("This Idempotency-Key was already used with a different request")


class RequestInProgressError(DomainError):
    """The request that owns this Idempotency-Key has not finished yet; try again shortly."""

    def __init__(self, order_id: int | None = None) -> None:
        super().__init__("A request with this Idempotency-Key is still being processed")
        self.order_id = order_id


class RefundFailedError(DomainError):
    """The payment provider did not refund. The cancellation is rolled back: the order stays
    CONFIRMED and its stock stays reserved, so it can simply be cancelled again later."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Refund failed: {reason}")
        self.reason = reason
