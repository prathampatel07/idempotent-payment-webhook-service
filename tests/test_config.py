"""Tests for environment-based configuration and safety validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings

STRONG_SECRET = "k9vX2mP7qL4nR8wT1yZ6bC3fH5jK0dA9"


def test_development_defaults_use_india_locale_and_no_hardcoded_secret() -> None:
    cfg = Settings(_env_file=None, APP_ENV="development")
    assert cfg.DEFAULT_CURRENCY == "INR"
    assert cfg.DEFAULT_TIMEZONE == "Asia/Kolkata"
    assert cfg.DATE_FORMAT == "%d/%m/%Y"
    assert cfg.WEBHOOK_SIGNING_SECRET is None
    assert cfg.is_sqlite is True
    assert cfg.DATABASE_URL == "sqlite:///./data/webhook_service.db"


def test_empty_secret_string_treated_as_missing_in_development() -> None:
    cfg = Settings(_env_file=None, APP_ENV="development", WEBHOOK_SIGNING_SECRET="   ")
    assert cfg.WEBHOOK_SIGNING_SECRET is None


def test_production_accepts_postgres_and_strong_secret() -> None:
    cfg = Settings(
        _env_file=None,
        APP_ENV="production",
        DEBUG=False,
        DATABASE_URL="postgresql+psycopg://app_user:UltraStr0ng!Pass@db.internal:5432/webhooks",
        WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
    )
    assert cfg.is_sqlite is False
    assert "UltraStr0ng!Pass" not in cfg.redacted_database_url
    assert "***" in cfg.redacted_database_url
    assert STRONG_SECRET not in repr(cfg)


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_deployed_env_requires_database_url_and_secret(env_name: str) -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL is required"):
        Settings(
            _env_file=None,
            APP_ENV=env_name,
            WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
        )

    with pytest.raises(ValidationError, match="WEBHOOK_SIGNING_SECRET is required"):
        Settings(
            _env_file=None,
            APP_ENV=env_name,
            DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
        )


def test_production_rejects_debug_mode() -> None:
    with pytest.raises(ValidationError, match="DEBUG must be false"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DEBUG=True,
            DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
            WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
        )


@pytest.mark.parametrize("env_name", ["staging", "production"])
def test_deployed_env_rejects_sqlite(env_name: str) -> None:
    with pytest.raises(ValidationError, match="SQLite is not allowed"):
        Settings(
            _env_file=None,
            APP_ENV=env_name,
            DATABASE_URL="sqlite:///./local.db",
            WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
        )


@pytest.mark.parametrize(
    "bad_secret",
    [
        "short-key",
        "changeme-1234567890-abcdef",
        "replace-with-a-real-32-character-key-now",
        "my-super-secret-value-1234567890-abcdef",
        "dev-only-example-placeholder-replace-with-random-secret",
        "dummy-signing-key-12345678901234567890",
    ],
)
def test_weak_or_placeholder_secrets_rejected(bad_secret: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_ENV="development", WEBHOOK_SIGNING_SECRET=bad_secret)
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
            WEBHOOK_SIGNING_SECRET=bad_secret,
        )


def test_production_rejects_secret_shorter_than_32_chars() -> None:
    short_but_random = "k9vX2mP7qL4nR8wT1yZ6bC3f"
    with pytest.raises(ValidationError, match="at least 32 characters"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
            WEBHOOK_SIGNING_SECRET=short_but_random,
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "mysql://user:pass@localhost:3306/webhooks",
        "postgresql://localhost:5432/",
        "postgresql://:5432/webhooks",
        "postgresql://user:pass@localhost:notaport/webhooks",
        "sqlite://",
    ],
)
def test_invalid_database_urls_rejected(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_ENV="testing", DATABASE_URL=bad_url)


@pytest.mark.parametrize(
    "overrides",
    [
        {"DEFAULT_CURRENCY": "USD"},
        {"DEFAULT_TIMEZONE": "UTC"},
        {"DEFAULT_TIMEZONE": "Invalid/Zone"},
        {"DATE_FORMAT": "%m/%d/%Y"},
        {"WEBHOOK_MAX_RETRIES": 0},
        {"WEBHOOK_LOCK_TIMEOUT_SECONDS": 2},
        {"IDEMPOTENCY_RETENTION_DAYS": 0},
        {"DB_POOL_SIZE": 0},
        {"WEBHOOK_MAX_BODY_BYTES": 512},
        {"APP_NAME": "   "},
    ],
)
def test_invalid_locale_and_numeric_settings_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, APP_ENV="testing", **overrides)


def test_redacted_url_handles_url_without_password() -> None:
    cfg = Settings(_env_file=None, APP_ENV="testing", DATABASE_URL="sqlite:///:memory:")
    assert cfg.redacted_database_url == "sqlite:///:memory:"


def test_api_keys_validation_rejects_placeholders_short_keys_and_duplicates() -> None:
    with pytest.raises(ValidationError, match="weak or placeholder"):
        Settings(
            _env_file=None,
            APP_ENV="development",
            API_ACCESS_KEY="dev-only-example-placeholder-replace-with-api-access-key",
        )

    with pytest.raises(ValidationError, match="at least 32 characters"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
            WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
            API_ACCESS_KEY="short-random-prod-key",
        )

    with pytest.raises(ValidationError, match="must be distinct"):
        Settings(
            _env_file=None,
            APP_ENV="testing",
            API_ACCESS_KEY=STRONG_SECRET,
            API_WEBHOOK_READONLY_KEY=STRONG_SECRET,
        )

    cfg = Settings(
        _env_file=None,
        APP_ENV="production",
        DATABASE_URL="postgresql+psycopg://app:pass@db.internal:5432/webhooks",
        WEBHOOK_SIGNING_SECRET=STRONG_SECRET,
        API_ACCESS_KEY="a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6",
        API_WEBHOOK_READONLY_KEY="q1W2e3R4t5Y6u7I8o9P0a1S2d3F4g5H6",
    )
    assert "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6" not in repr(cfg)
    assert "q1W2e3R4t5Y6u7I8o9P0a1S2d3F4g5H6" not in repr(cfg)
