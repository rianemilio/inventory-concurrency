from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

type LockStrategy = Literal["pessimistic", "optimistic", "atomic"]


class Settings(BaseSettings):
    """Application settings, read from environment variables (or a .env file)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://estoque:estoque@localhost:5432/estoque"
    # Connection pool size. Concurrency tests need one real connection per
    # concurrent order, otherwise "simultaneous" requests just queue in the pool.
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # How stock is protected against concurrent orders (see app/stock/).
    lock_strategy: LockStrategy = "pessimistic"
    # Transient conflicts (version mismatch, deadlock, serialization failure) re-run the
    # whole stock transaction: up to `max_retries` extra attempts, with exponential
    # backoff (base delay doubles each time, capped) and full jitter.
    max_retries: int = 20
    retry_base_delay_ms: float = 5.0

    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # Serves the /demo page and POST /demo/run, which fires hundreds of concurrent
    # transactions on demand. Off by default: only meant for local demonstrations.
    enable_demo: bool = False

    # Orders left PENDING (the process died between Tx1 and Tx2) are expired by a background
    # task. The timeout must be longer than the slowest legitimate Tx2, retries included.
    reaper_enabled: bool = True
    reaper_interval_seconds: float = Field(default=60, gt=0)
    pending_timeout_seconds: float = Field(default=300, gt=0)
    # How long an Idempotency-Key is remembered. After that the same key starts a new order.
    idempotency_ttl_hours: float = Field(default=24, gt=0)
