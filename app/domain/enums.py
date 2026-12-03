from enum import StrEnum


class OrderStatus(StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class MovementReason(StrEnum):
    INITIAL = "INITIAL"
    RESTOCK = "RESTOCK"
    ORDER = "ORDER"
    CANCELLATION = "CANCELLATION"
