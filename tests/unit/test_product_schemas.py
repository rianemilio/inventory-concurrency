from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.api.products import ProductCreate, ProductUpdate


def test_create_defaults_initial_quantity_to_zero() -> None:
    product = ProductCreate(sku="A-1", name="Widget", price=Decimal("9.90"))

    assert product.initial_quantity == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"price": Decimal("-0.01")},
        {"price": Decimal("1.999")},  # more than 2 decimal places
        {"price": Decimal("10000000000.00")},  # exceeds numeric(12,2)
        {"initial_quantity": -1},
        {"sku": ""},
        {"sku": "x" * 65},
        {"name": ""},
    ],
)
def test_create_rejects_invalid_values(overrides: dict[str, object]) -> None:
    data: dict[str, object] = {"sku": "A-1", "name": "Widget", "price": Decimal("9.90")}
    data.update(overrides)

    with pytest.raises(ValidationError):
        ProductCreate.model_validate(data)


def test_update_rejects_stock_and_sku_fields() -> None:
    with pytest.raises(ValidationError):
        ProductUpdate.model_validate({"available_quantity": 5})
    with pytest.raises(ValidationError):
        ProductUpdate.model_validate({"sku": "NEW"})
