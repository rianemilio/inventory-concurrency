"""Request types bounded to what the database columns can actually hold.

Past those bounds PostgreSQL raises an error (bigint or integer out of range, NUL in a
text column) that would surface as a 500, so they are rejected at the edge with a 422.
Integers in JSON bodies are strict: `true` or `"5"` are not quantities.
"""

from typing import Annotated

from fastapi import Header, Path, Query
from pydantic import AfterValidator, Field

from app.domain.limits import MAX_BIGINT, MAX_INT32

# URL path and query parameters (strings in the URL, so parsed leniently).
ProductId = Annotated[int, Path(ge=1, le=MAX_BIGINT)]
OrderId = Annotated[int, Path(ge=1, le=MAX_BIGINT)]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0, le=MAX_BIGINT)]

# JSON body integers.
BodyId = Annotated[int, Field(strict=True, ge=1, le=MAX_BIGINT)]
Quantity = Annotated[int, Field(strict=True, gt=0, le=MAX_INT32)]
InitialQuantity = Annotated[int, Field(strict=True, ge=0, le=MAX_INT32)]


def _storable(value: str) -> str:
    """PostgreSQL text cannot hold NUL, and lone surrogates cannot be encoded as UTF-8."""
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be valid Unicode text") from None
    return value


Sku = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_storable)]
ProductName = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_storable)]

# Idempotency-Key header: any client-chosen string (a UUID is the usual choice), kept to a
# conservative alphabet so it is safe in logs and as a database key.
IdempotencyKeyHeader = Annotated[
    str | None,
    Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
]
