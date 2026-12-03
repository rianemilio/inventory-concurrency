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
