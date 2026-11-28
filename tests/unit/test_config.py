import pytest

from app.config import Settings


def test_settings_read_database_url_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://user:pw@db:5432/other")

    settings = Settings()

    assert settings.database_url == "postgresql+asyncpg://user:pw@db:5432/other"


def test_settings_reject_invalid_pool_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_POOL_SIZE", "not-a-number")

    with pytest.raises(ValueError):
        Settings()
