"""Application settings, read from environment variables (and `.env` in development)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

API_ROOT = Path(__file__).resolve().parents[2]
DEV_JWT_SECRET = "dev-only-change-me-sayyara-jwt-secret-0000000000"  # noqa: S105


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    env: Literal["development", "test", "production"] = "development"
    app_name: str = "Sayyara API"
    version: str = "1.0.0"

    # Database. Unset locally: an embedded PostgreSQL (pgserver) is started in EMBEDDED_PG_DIR.
    database_url: str | None = None
    embedded_pg_dir: Path = API_ROOT / ".pgdata"
    db_pool_size: int = 10
    run_migrations: bool = True
    seed_on_startup: bool = True

    # Auth
    jwt_secret: str = DEV_JWT_SECRET
    access_token_ttl_minutes: int = 15
    refresh_token_ttl_days: int = 30
    refresh_reuse_grace_seconds: int = 10
    cookie_secure: bool | None = None  # None = secure in production only

    # HTTP
    web_origin: str = "http://localhost:3004"
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 600
    auth_rate_limit_per_minute: int = 20
    max_upload_mb: int = 8

    # Business rules
    hold_minutes: int = 15
    cleaning_buffer_minutes: int = 120
    free_cancellation_hours: int = 48
    deposit_release_days: int = 21
    min_lead_minutes: int = 60
    max_rental_days: int = 90
    default_commission_bps: int = 1200

    # Payments: a Stripe secret key switches the gateway from the mock to Stripe PaymentIntents.
    stripe_secret_key: str | None = None
    stripe_test_payment_method: str = "pm_card_visa"

    # Claude (licence scan, damage check). Credentials come from ANTHROPIC_API_KEY or an
    # `ant auth login` profile; AI_ENABLED=false forces the manual/demo fallbacks.
    ai_enabled: bool = True
    anthropic_model: str = "claude-opus-5-5"
    ai_timeout_seconds: float = 45.0
    ai_circuit_breaker_seconds: int = 300

    # Background jobs (Postgres-backed queue)
    jobs_enabled: bool = True
    job_workers: int = 2
    job_poll_seconds: float = 1.0
    scheduler_interval_seconds: float = 30.0

    log_level: str = "INFO"
    log_json: bool | None = None  # None = JSON in production, console otherwise

    @model_validator(mode="after")
    def _production_guards(self) -> Settings:
        if self.env == "production":
            if self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET must be set to a random value of 32+ characters")
            if not self.database_url:
                raise ValueError("DATABASE_URL is required in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def secure_cookies(self) -> bool:
        return self.is_production if self.cookie_secure is None else self.cookie_secure

    @property
    def json_logs(self) -> bool:
        return self.is_production if self.log_json is None else self.log_json

    @property
    def cors_origins(self) -> list[str]:
        return [
            origin.strip().rstrip("/") for origin in self.web_origin.split(",") if origin.strip()
        ]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def normalize_database_url(url: str) -> str:
    """Turn a libpq-style URL (Neon, Render, Heroku) into one SQLAlchemy + asyncpg accept.

    - `postgres://` / `postgresql://` become `postgresql+asyncpg://`
    - `sslmode=require` becomes asyncpg's `ssl=require`; libpq-only options are dropped
    """
    parts = urlsplit(url)
    scheme = parts.scheme
    if scheme in {"postgres", "postgresql"}:
        scheme = "postgresql+asyncpg"
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            if value not in {"disable", "allow"}:
                query.append(("ssl", "require" if value in {"prefer", "require"} else value))
        elif key in {"channel_binding", "options", "target_session_attrs", "gssencmode"}:
            continue
        else:
            query.append((key, value))
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
