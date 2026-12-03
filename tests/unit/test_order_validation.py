import pytest

from app.domain.errors import InvalidOrderError
from app.services.orders import OrderLine, validate_lines


def test_valid_lines_pass() -> None:
    validate_lines([OrderLine(1, 2), OrderLine(2, 1)])


def test_empty_order_is_rejected() -> None:
    with pytest.raises(InvalidOrderError, match="at least one item"):
        validate_lines([])


@pytest.mark.parametrize("quantity", [0, -3])
def test_non_positive_quantity_is_rejected(quantity: int) -> None:
    with pytest.raises(InvalidOrderError, match="must be positive"):
        validate_lines([OrderLine(1, quantity)])


def test_duplicated_product_is_rejected_and_reported() -> None:
    with pytest.raises(InvalidOrderError, match=r"Duplicated products in order: \[7\]"):
        validate_lines([OrderLine(7, 1), OrderLine(2, 1), OrderLine(7, 4)])
