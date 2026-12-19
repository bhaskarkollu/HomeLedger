"""Application settings, loaded from environment variables and `.env`."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "HomeLedger"
    environment: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    log_json: bool = True

    # Auth
    secret_key: SecretStr = Field(default=SecretStr("change-me-in-env"))
    access_token_min: int = 15
    refresh_token_days: int = 7
    cookie_secure: bool = False  # set true behind HTTPS
    login_rate_per_min: int = 5
    min_password_length: int = 8
    invite_days: int = 7

    # Stores
    mongo_uri: str = "mongodb://mongo:27017/homeledger"
    mongo_db: str = "homeledger"
    postgres_dsn: str = "postgresql+asyncpg://hl:hl@postgres:5432/homeledger"
    redis_url: str = "redis://redis:6379/0"
    crawl_redis_url: str = "redis://redis:6379/1"
    celery_broker_url: str | None = None
    celery_result_backend: str | None = None

    # Seeding (setup scripts / migrate service)
    seed_admin: bool = True
    seed_test_user: bool = True
    seed_demo_data: bool = True

    # Limits
    health_timeout_s: float = 2.0
    max_upload_mb: int = 20
    cors_origins: list[str] = []
    crawl_batch_size: int = 200

    @property
    def broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def result_backend(self) -> str:
        return self.celery_result_backend or self.redis_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
