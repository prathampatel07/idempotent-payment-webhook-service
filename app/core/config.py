"""Environment-based application configuration with strict safety validation."""

from __future__ import annotations

from functools import lru_cache
import hmac
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ALLOWED_DB_SCHEMES = frozenset(
    {
        "sqlite",
        "postgresql",
        "postgresql+psycopg",
        "postgresql+psycopg2",
    }
)
_POSTGRES_SCHEMES = frozenset(
    {
        "postgresql",
        "postgresql+psycopg",
        "postgresql+psycopg2",
    }
)
_PLACEHOLDER_SECRET_MARKERS = (
    "changeme",
    "change-me",
    "change_me",
    "replace-with",
    "replace_with",
    "your-secret",
    "your_secret",
    "dev-only",
    "dev_only",
    "insecure",
    "dummy",
    "sample",
    "example",
    "placeholder",
    "default",
    "password",
    "secret",
)


def _redact_url_password(raw_url: str) -> str:
    """Return a database URL with any embedded password masked."""
    parsed = urlsplit(raw_url)
    if not parsed.password:
        return raw_url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    user = parsed.username or ""
    netloc = f"{user}:***@{host}{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


class Settings(BaseSettings):
    """Validated runtime settings loaded from environment variables or `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    APP_NAME: str = "Idempotent Payment Webhook Service"
    APP_ENV: Literal["development", "testing", "staging", "production"] = "development"
    DEBUG: bool = False
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Database
    DATABASE_URL: str | None = None
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=100)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=100)
    DB_CONNECT_TIMEOUT_SECONDS: int = Field(default=10, ge=1, le=120)

    # Webhook security (no hardcoded secrets; enforced on startup in staging/production)
    WEBHOOK_SIGNING_SECRET: SecretStr | None = None
    WEBHOOK_MAX_BODY_BYTES: int = Field(default=1_048_576, ge=1024, le=10_485_760)

    # REST API Bearer keys (no hardcoded secrets; fail closed if unconfigured when endpoints are called)
    API_ACCESS_KEY: SecretStr | None = None
    API_WEBHOOK_READONLY_KEY: SecretStr | None = None

    # Processing & idempotency parameters
    WEBHOOK_MAX_RETRIES: int = Field(default=5, ge=1, le=20)
    WEBHOOK_LOCK_TIMEOUT_SECONDS: int = Field(default=60, ge=5, le=3600)
    IDEMPOTENCY_RETENTION_DAYS: int = Field(default=90, ge=1, le=3650)

    # India locale foundation
    DEFAULT_CURRENCY: Literal["INR"] = "INR"
    DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    DATE_FORMAT: Literal["%d/%m/%Y"] = "%d/%m/%Y"

    @field_validator("APP_NAME")
    @classmethod
    def _validate_app_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("APP_NAME must not be empty.")
        return stripped

    @field_validator("DEFAULT_TIMEZONE")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("DEFAULT_TIMEZONE must not be empty.")
        try:
            ZoneInfo(stripped)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone: {value!r}.") from exc
        if stripped != "Asia/Kolkata":
            raise ValueError(
                f"DEFAULT_TIMEZONE must be 'Asia/Kolkata' for India locale (got {value!r})."
            )
        return stripped

    @field_validator("WEBHOOK_SIGNING_SECRET", "API_ACCESS_KEY", "API_WEBHOOK_READONLY_KEY", mode="before")
    @classmethod
    def _normalize_empty_secret(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _normalize_empty_database_url(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_cross_field_rules(self) -> Settings:
        is_deployed = self.APP_ENV in {"staging", "production"}

        if self.APP_ENV == "production" and self.DEBUG:
            raise ValueError("DEBUG must be false when APP_ENV is 'production'.")

        # Validate or default DATABASE_URL.
        if self.DATABASE_URL is None:
            if is_deployed:
                raise ValueError(
                    f"DATABASE_URL is required when APP_ENV is {self.APP_ENV!r}."
                )
            self.DATABASE_URL = "sqlite:///./data/webhook_service.db"

        try:
            parsed = urlsplit(self.DATABASE_URL)
            # Trigger port validation eagerly.
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("DATABASE_URL is not a valid URL.") from exc

        scheme = parsed.scheme.lower()
        if scheme not in _ALLOWED_DB_SCHEMES:
            allowed = ", ".join(sorted(_ALLOWED_DB_SCHEMES))
            raise ValueError(
                f"Unsupported DATABASE_URL scheme {scheme!r}. Allowed: {allowed}."
            )

        if scheme in _POSTGRES_SCHEMES and (not parsed.hostname or not parsed.path.lstrip("/")):
            raise ValueError(
                "PostgreSQL DATABASE_URL must include both a hostname and a database name."
            )

        if scheme == "sqlite" and not parsed.path:
            raise ValueError("SQLite DATABASE_URL must include a database path or ':memory:'.")

        if is_deployed and scheme not in _POSTGRES_SCHEMES:
            raise ValueError(
                f"SQLite is not allowed when APP_ENV is {self.APP_ENV!r}; configure PostgreSQL."
            )

        # Validate secrets without leaking their values.
        if self.WEBHOOK_SIGNING_SECRET is None:
            if is_deployed:
                raise ValueError(
                    f"WEBHOOK_SIGNING_SECRET is required when APP_ENV is {self.APP_ENV!r}."
                )
        else:
            self._validate_secret_strength(
                "WEBHOOK_SIGNING_SECRET",
                self.WEBHOOK_SIGNING_SECRET,
                is_deployed=is_deployed,
            )

        for field_name, secret_val in (
            ("API_ACCESS_KEY", self.API_ACCESS_KEY),
            ("API_WEBHOOK_READONLY_KEY", self.API_WEBHOOK_READONLY_KEY),
        ):
            if secret_val is not None:
                self._validate_secret_strength(
                    field_name,
                    secret_val,
                    is_deployed=is_deployed,
                )

        if (
            self.API_ACCESS_KEY is not None
            and self.API_WEBHOOK_READONLY_KEY is not None
            and hmac.compare_digest(
                self.API_ACCESS_KEY.get_secret_value().encode("utf-8"),
                self.API_WEBHOOK_READONLY_KEY.get_secret_value().encode("utf-8"),
            )
        ):
            raise ValueError(
                "API_ACCESS_KEY and API_WEBHOOK_READONLY_KEY must be distinct values."
            )

        return self

    def _validate_secret_strength(
        self,
        field_name: str,
        secret_value: SecretStr,
        *,
        is_deployed: bool,
    ) -> None:
        raw_secret = secret_value.get_secret_value()
        min_len = 32 if is_deployed else 16
        if len(raw_secret) < min_len:
            raise ValueError(
                f"{field_name} must be at least {min_len} characters "
                f"for APP_ENV={self.APP_ENV!r}."
            )
        lowered = raw_secret.lower()
        if any(marker == lowered or marker in lowered for marker in _PLACEHOLDER_SECRET_MARKERS):
            # Reject obvious weak/placeholder values regardless of environment.
            raise ValueError(
                f"{field_name} appears to contain a weak or placeholder value."
            )

    @property
    def is_sqlite(self) -> bool:
        """Return True when the configured database uses SQLite."""
        assert self.DATABASE_URL is not None
        return urlsplit(self.DATABASE_URL).scheme.lower() == "sqlite"

    @property
    def redacted_database_url(self) -> str:
        """Return DATABASE_URL safe for logs (passwords redacted)."""
        assert self.DATABASE_URL is not None
        return _redact_url_password(self.DATABASE_URL)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings loaded from the environment."""
    return Settings()
