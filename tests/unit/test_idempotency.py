import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.idempotency import hash_request


def test_the_same_request_always_has_the_same_hash() -> None:
    assert hash_request([(1, 2), (3, 4)]) == hash_request([(1, 2), (3, 4)])
    assert len(hash_request([(1, 2)])) == 64  # a SHA-256 in hex


def test_the_order_of_the_items_does_not_change_the_request() -> None:
    assert hash_request([(1, 2), (3, 4)]) == hash_request([(3, 4), (1, 2)])


@pytest.mark.parametrize(
    "other",
    [
        [(1, 3), (3, 4)],  # another quantity
        [(2, 2), (3, 4)],  # another product
        [(1, 2)],  # fewer items
        [(1, 2), (3, 4), (5, 6)],  # more items
        [(12, 34)],  # not the same digits glued together
    ],
)
def test_a_different_request_has_a_different_hash(other: list[tuple[int, int]]) -> None:
    assert hash_request(other) != hash_request([(1, 2), (3, 4)])


def test_the_key_is_remembered_for_a_day_by_default() -> None:
    assert Settings().idempotency_ttl_hours == 24


@pytest.mark.parametrize("value", [0, -1])
def test_the_ttl_must_be_positive(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"idempotency_ttl_hours": value})
