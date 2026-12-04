"""Limits imposed by the column types. Beyond them PostgreSQL raises an error."""

MAX_BIGINT = 2**63 - 1  # id columns (BIGINT)
MAX_INT32 = 2**31 - 1  # quantity columns (INTEGER); also the most stock a product can hold
