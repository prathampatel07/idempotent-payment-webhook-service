"""Pydantic v2 schemas for provider-independent payment webhook ingestion and errors."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.core.locale import DEFAULT_CURRENCY, ensure_utc, format_datetime_ist, format_inr, from_minor_units
from app.db.models import WebhookEvent

_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,49}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class ErrorDetail(BaseModel):
    """Machine-readable API error payload."""

    code: str = Field(examples=["invalid_signature"])
    message: str = Field(examples=["Webhook signature verification failed."])
    details: list[dict[str, Any]] | None = Field(default=None)


class ErrorResponse(BaseModel):
    """Standard envelope returned by all webhook API error responses."""

    error: ErrorDetail


class PaymentWebhookPayload(BaseModel):
    """Provider-independent payment webhook payload schema."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "provider": "razorpay",
                "event_id": "evt_N9xK2mP7qL4nR8",
                "event_type": "payment.captured",
                "payment_id": "pay_M8wT1yZ6bC3fH5",
                "amount_minor": 125050,
                "currency": "INR",
                "occurred_at": "2026-12-24T13:50:00+05:30",
                "event_sequence": 2,
                "data": {
                    "loan_reference": "LN-SHOP-001",
                    "merchant_reference": "SHOP-001",
                    "method": "upi",
                },
            }
        },
    )

    provider: str = Field(
        min_length=1,
        max_length=50,
        description="Normalized payment gateway identifier (e.g., razorpay, cashfree, payu).",
    )
    event_id: str = Field(
        min_length=1,
        max_length=128,
        description="Unique event identifier assigned by the payment provider.",
    )
    event_type: str = Field(
        min_length=1,
        max_length=100,
        description="Gateway event name (e.g., payment.authorized, payment.captured).",
    )
    payment_id: str = Field(
        min_length=1,
        max_length=128,
        description="Provider payment/transaction identifier.",
    )
    amount_minor: StrictInt = Field(
        ge=0,
        description="Exact payment amount in integer minor units (paise for INR). Floats are rejected.",
    )
    currency: str = Field(
        default=DEFAULT_CURRENCY,
        min_length=3,
        max_length=3,
        description="Three-letter uppercase ISO 4217 currency code (defaults to INR).",
    )
    occurred_at: datetime = Field(
        description="Timezone-aware ISO-8601 timestamp when the event occurred at the provider.",
    )
    event_sequence: StrictInt | None = Field(
        default=None,
        ge=0,
        description="Optional monotonic sequence number supplied by the provider.",
    )
    data: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional provider-specific metadata payload.",
    )

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        normalized = value.lower()
        if not _PROVIDER_RE.match(normalized):
            raise ValueError(
                "provider must start with an alphanumeric character and contain only "
                "lowercase letters, digits, '.', '_', or '-'."
            )
        return normalized

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        if not _CURRENCY_RE.match(value):
            raise ValueError("currency must be a 3-letter uppercase ISO 4217 code (e.g., INR).")
        return value

    @field_validator("occurred_at")
    @classmethod
    def _validate_occurred_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class WebhookEventSummary(BaseModel):
    """Persisted webhook event summary returned after authenticated ingestion."""

    id: str
    provider: str
    provider_event_id: str
    provider_payment_id: str
    event_type: str
    amount_minor: int
    currency: str
    amount_formatted: str
    status: str
    signature_verified: bool
    provider_event_at_utc: datetime
    received_at_utc: datetime
    received_at_ist: str

    @classmethod
    def from_model(cls, model: WebhookEvent) -> WebhookEventSummary:
        assert model.provider_payment_id is not None
        assert model.amount_minor is not None
        formatted_amount = (
            format_inr(model.amount_minor)
            if model.currency == DEFAULT_CURRENCY
            else f"{model.currency} {from_minor_units(model.amount_minor)}"
        )
        return cls(
            id=model.id,
            provider=model.provider,
            provider_event_id=model.provider_event_id,
            provider_payment_id=model.provider_payment_id,
            event_type=model.event_type,
            amount_minor=model.amount_minor,
            currency=model.currency,
            amount_formatted=formatted_amount,
            status=model.status,
            signature_verified=model.signature_verified,
            provider_event_at_utc=model.provider_event_at,
            received_at_utc=model.received_at,
            received_at_ist=format_datetime_ist(model.received_at),
        )


class WebhookIngestResponse(BaseModel):
    """Success envelope returned by ``POST /api/v1/webhooks/payments``."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "status": "accepted",
                "message": "Webhook authenticated and recorded for processing.",
                "event": {
                    "id": "550e8400-e29b-41d4-a716-446655440000",
                    "provider": "razorpay",
                    "provider_event_id": "evt_N9xK2mP7qL4nR8",
                    "provider_payment_id": "pay_M8wT1yZ6bC3fH5",
                    "event_type": "payment.captured",
                    "amount_minor": 125050,
                    "currency": "INR",
                    "amount_formatted": "₹1,250.50",
                    "status": "received",
                    "signature_verified": True,
                    "provider_event_at_utc": "2026-12-24T08:20:00Z",
                    "received_at_utc": "2026-12-24T08:20:01Z",
                    "received_at_ist": "24/12/2026 13:50:01 IST",
                },
            }
        }
    )

    status: Literal["accepted"] = "accepted"
    message: str = "Webhook authenticated and recorded for processing."
    event: WebhookEventSummary
