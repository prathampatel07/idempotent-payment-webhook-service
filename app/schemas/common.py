"""Shared Pydantic validation helpers for provider and currency identifiers."""

from __future__ import annotations

import re

PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,49}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def normalize_provider(value: str) -> str:
    """Normalize and validate a payment provider identifier."""
    normalized = value.strip().lower()
    if not PROVIDER_RE.match(normalized):
        raise ValueError(
            "provider must start with an alphanumeric character and contain only "
            "lowercase letters, digits, '.', '_', or '-'."
        )
    return normalized


def validate_currency_code(value: str) -> str:
    """Validate a 3-letter uppercase ISO 4217 currency code."""
    if not CURRENCY_RE.match(value):
        raise ValueError("currency must be a 3-letter uppercase ISO 4217 code (e.g., INR).")
    return value
