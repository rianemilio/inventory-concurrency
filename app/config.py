from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from environment variables (or a .env file)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://estoque:estoque@localhost:5432/estoque"
    # Connection pool size. Concurrency tests need one real connection per
    # concurrent order, otherwise "simultaneous" requests just queue in the pool.
    db_pool_size: int = 10
    db_max_overflow: int = 10
