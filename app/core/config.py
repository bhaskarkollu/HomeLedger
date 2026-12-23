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

    # Time zone used for "today", return deadlines, digests and payment due dates
    app_timezone: str = "UTC"
    # Public URL used in email/SMS links (e.g. https://trackrwise.com)
    public_base_url: str = "http://localhost:8000"

    # Outgoing email (SMTP). Empty host = emails are only logged to the outbox.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = "HomeLedger <alerts@homeledger.local>"
    smtp_starttls: bool = True
    smtp_ssl: bool = False

    # Outgoing/incoming SMS (Twilio, your own account). Empty = SMS only logged.
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_from: str = ""

    # Email replies: IMAP mailbox that receives replies to alert emails (optional)
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_folder: str = "INBOX"
    # Shared secret for POST /api/v1/inbound/email (mail-provider webhooks)
    inbound_secret: SecretStr = SecretStr("")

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
