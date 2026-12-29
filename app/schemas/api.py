"""Pydantic v2 schemas for Day 4 operational REST endpoints, filtering, and pagination."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.locale import (
    ensure_utc,
    format_currency_minor,
    format_datetime_ist,
    format_optional_datetime_ist,
)
from app.db.models import IdempotencyLedger, PaymentRecord, PaymentStatus, WebhookEvent, WebhookEventStatus

_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,49}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _validate_optional_provider(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError("provider filter must not be blank.")
    if not _PROVIDER_RE.match(normalized):
        raise ValueError(
            "provider must start with an alphanumeric character and contain only "
            "lowercase letters, digits, '.', '_', or '-'."
        )
    return normalized


def _validate_optional_non_empty(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} filter must not be blank.")
    return stripped


class PaginationParams(BaseModel):
    """Validated limit/offset pagination parameters."""

    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=20, ge=1, le=100, description="Items per page (1 to 100).")
    offset: int = Field(default=0, ge=0, le=100_000, description="Zero-based row offset.")


class PaymentFilterParams(BaseModel):
    """Validated filter and sort options for listing payment records."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, max_length=50)
    status: PaymentStatus | None = None
    loan_reference: str | None = Field(default=None, max_length=64)
    merchant_reference: str | None = Field(default=None, max_length=64)
    provider_payment_id: str | None = Field(default=None, max_length=128)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    created_from: datetime | None = None
    created_to: datetime | None = None
    sort_order: Literal["asc", "desc"] = "desc"

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str | None) -> str | None:
        return _validate_optional_provider(value)

    @field_validator("loan_reference", "merchant_reference", "provider_payment_id")
    @classmethod
    def _validate_non_empty_refs(cls, value: str | None, info: object) -> str | None:
        field_name = getattr(info, "field_name", "filter")
        return _validate_optional_non_empty(value, field_name)

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _CURRENCY_RE.match(value):
            raise ValueError("currency must be a 3-letter uppercase ISO 4217 code (e.g., INR).")
        return value

    @field_validator("created_from", "created_to")
    @classmethod
    def _validate_utc_bounds(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_range(self) -> PaymentFilterParams:
        if self.created_from is not None and self.created_to is not None:
            if self.created_from > self.created_to:
                raise ValueError("created_from must be less than or equal to created_to.")
        return self


class WebhookEventFilterParams(BaseModel):
    """Validated filter and sort options for listing webhook event records."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, max_length=50)
    status: WebhookEventStatus | None = None
    event_type: str | None = Field(default=None, max_length=100)
    provider_payment_id: str | None = Field(default=None, max_length=128)
    payment_record_id: UUID | None = None
    signature_verified: bool | None = None
    received_from: datetime | None = None
    received_to: datetime | None = None
    sort_order: Literal["asc", "desc"] = "desc"

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str | None) -> str | None:
        return _validate_optional_provider(value)

    @field_validator("event_type", "provider_payment_id")
    @classmethod
    def _validate_non_empty_text(cls, value: str | None, info: object) -> str | None:
        field_name = getattr(info, "field_name", "filter")
        return _validate_optional_non_empty(value, field_name)

    @field_validator("received_from", "received_to")
    @classmethod
    def _validate_utc_bounds(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_range(self) -> WebhookEventFilterParams:
        if self.received_from is not None and self.received_to is not None:
            if self.received_from > self.received_to:
                raise ValueError("received_from must be less than or equal to received_to.")
        return self


class PaginationMeta(BaseModel):
    """Consistent pagination metadata envelope."""

    total: int = Field(ge=0, description="Total matching records.")
    limit: int = Field(ge=1, le=100, description="Maximum items requested per page.")
    offset: int = Field(ge=0, description="Current zero-based offset.")
    count: int = Field(ge=0, description="Number of items returned in this page.")
    has_next: bool = Field(description="True when additional records exist past this page.")
    has_previous: bool = Field(description="True when offset > 0.")

    @classmethod
    def build(cls, *, total: int, limit: int, offset: int, count: int) -> PaginationMeta:
        return cls(
            total=total,
            limit=limit,
            offset=offset,
            count=count,
            has_next=(offset + count) < total,
            has_previous=offset > 0,
        )


class PaymentRecordResponse(BaseModel):
    """Canonical payment record projection with UTC and Asia/Kolkata presentation fields."""

    id: str
    provider: str
    provider_payment_id: str
    loan_reference: str | None
    merchant_reference: str | None
    amount_minor: int
    currency: str
    amount_formatted: str
    current_status: str
    last_event_id: str | None
    last_event_type: str | None
    last_event_occurred_at_utc: datetime | None
    last_event_occurred_at_ist: str | None
    last_event_sequence: int | None
    version: int
    created_at_utc: datetime
    created_at_ist: str
    updated_at_utc: datetime
    updated_at_ist: str

    @classmethod
    def from_model(cls, model: PaymentRecord) -> PaymentRecordResponse:
        return cls(
            id=model.id,
            provider=model.provider,
            provider_payment_id=model.provider_payment_id,
            loan_reference=model.loan_reference,
            merchant_reference=model.merchant_reference,
            amount_minor=model.amount_minor,
            currency=model.currency,
            amount_formatted=format_currency_minor(model.amount_minor, model.currency),
            current_status=model.current_status,
            last_event_id=model.last_event_id,
            last_event_type=model.last_event_type,
            last_event_occurred_at_utc=model.last_event_occurred_at,
            last_event_occurred_at_ist=format_optional_datetime_ist(model.last_event_occurred_at),
            last_event_sequence=model.last_event_sequence,
            version=model.version,
            created_at_utc=model.created_at,
            created_at_ist=format_datetime_ist(model.created_at),
            updated_at_utc=model.updated_at,
            updated_at_ist=format_datetime_ist(model.updated_at),
        )


class IdempotencySummaryResponse(BaseModel):
    """Non-sensitive idempotency ledger state attached to a webhook event."""

    id: str
    idempotency_key: str
    status: str
    attempt_count: int
    response_status_code: int | None
    first_seen_at_utc: datetime
    first_seen_at_ist: str
    last_seen_at_utc: datetime
    last_seen_at_ist: str
    completed_at_utc: datetime | None
    completed_at_ist: str | None
    expires_at_utc: datetime | None
    expires_at_ist: str | None

    @classmethod
    def from_model(cls, model: IdempotencyLedger) -> IdempotencySummaryResponse:
        return cls(
            id=model.id,
            idempotency_key=model.idempotency_key,
            status=model.status,
            attempt_count=model.attempt_count,
            response_status_code=model.response_status_code,
            first_seen_at_utc=model.first_seen_at,
            first_seen_at_ist=format_datetime_ist(model.first_seen_at),
            last_seen_at_utc=model.last_seen_at,
            last_seen_at_ist=format_datetime_ist(model.last_seen_at),
            completed_at_utc=model.completed_at,
            completed_at_ist=format_optional_datetime_ist(model.completed_at),
            expires_at_utc=model.expires_at,
            expires_at_ist=format_optional_datetime_ist(model.expires_at),
        )


class WebhookEventDetailResponse(BaseModel):
    """Detailed webhook event record without exposing raw sensitive payloads or secrets."""

    id: str
    provider: str
    provider_event_id: str
    provider_payment_id: str | None
    payment_record_id: str | None
    event_type: str
    payload_hash: str
    signature_header: str | None
    signature_verified: bool
    amount_minor: int | None
    currency: str
    amount_formatted: str | None
    status: str
    processing_attempts: int
    max_attempts: int
    duplicate_count: int
    last_error_code: str | None
    last_error_message: str | None
    next_retry_at_utc: datetime | None
    next_retry_at_ist: str | None
    provider_event_at_utc: datetime
    provider_event_at_ist: str
    provider_event_sequence: int | None
    received_at_utc: datetime
    received_at_ist: str
    processed_at_utc: datetime | None
    processed_at_ist: str | None
    created_at_utc: datetime
    created_at_ist: str
    updated_at_utc: datetime
    updated_at_ist: str
    idempotency: IdempotencySummaryResponse | None = None

    @classmethod
    def from_model(cls, model: WebhookEvent) -> WebhookEventDetailResponse:
        formatted_amount = (
            format_currency_minor(model.amount_minor, model.currency)
            if model.amount_minor is not None
            else None
        )
        return cls(
            id=model.id,
            provider=model.provider,
            provider_event_id=model.provider_event_id,
            provider_payment_id=model.provider_payment_id,
            payment_record_id=model.payment_record_id,
            event_type=model.event_type,
            payload_hash=model.payload_hash,
            signature_header=model.signature_header,
            signature_verified=model.signature_verified,
            amount_minor=model.amount_minor,
            currency=model.currency,
            amount_formatted=formatted_amount,
            status=model.status,
            processing_attempts=model.processing_attempts,
            max_attempts=model.max_attempts,
            duplicate_count=model.duplicate_count,
            last_error_code=model.last_error_code,
            last_error_message=model.last_error_message,
            next_retry_at_utc=model.next_retry_at,
            next_retry_at_ist=format_optional_datetime_ist(model.next_retry_at),
            provider_event_at_utc=model.provider_event_at,
            provider_event_at_ist=format_datetime_ist(model.provider_event_at),
            provider_event_sequence=model.provider_event_sequence,
            received_at_utc=model.received_at,
            received_at_ist=format_datetime_ist(model.received_at),
            processed_at_utc=model.processed_at,
            processed_at_ist=format_optional_datetime_ist(model.processed_at),
            created_at_utc=model.created_at,
            created_at_ist=format_datetime_ist(model.created_at),
            updated_at_utc=model.updated_at,
            updated_at_ist=format_datetime_ist(model.updated_at),
            idempotency=(
                IdempotencySummaryResponse.from_model(model.idempotency_entry)
                if model.idempotency_entry is not None
                else None
            ),
        )


class PaginatedPaymentsResponse(BaseModel):
    """Paginated collection response for payment records."""

    items: list[PaymentRecordResponse]
    pagination: PaginationMeta


class PaginatedWebhookEventsResponse(BaseModel):
    """Paginated collection response for webhook event records."""

    items: list[WebhookEventDetailResponse]
    pagination: PaginationMeta


class HealthResponse(BaseModel):
    """Public non-sensitive service liveness response."""

    status: Literal["ok"] = "ok"
    service: str
    environment: str
    currency: str
    timezone: str
    timestamp_utc: datetime
    timestamp_ist: str
