"""Core database schema for idempotent payment webhook ingestion.

Dependency DAG (no circular foreign keys):
    payment_records  <--  webhook_events  <--  idempotency_ledger

All monetary columns store exact integer minor units (paise for INR).
All timestamp columns store timezone-aware UTC timestamps (converted to IST
only at presentation boundaries).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.locale import DEFAULT_CURRENCY, utc_now
from app.db.base import Base
from app.db.types import UTCDateTime


def _new_uuid() -> str:
    return str(uuid.uuid4())


class PaymentStatus(StrEnum):
    """Canonical lifecycle states for a micro-lending payment record."""

    PENDING = "pending"
    AUTHORIZED = "authorized"
    CAPTURED = "captured"
    FAILED = "failed"
    REFUND_PENDING = "refund_pending"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"
    DISPUTED = "disputed"


class WebhookEventStatus(StrEnum):
    """Processing states for an incoming provider webhook event."""

    RECEIVED = "received"
    PROCESSING = "processing"
    PROCESSED = "processed"
    IGNORED_OUT_OF_ORDER = "ignored_out_of_order"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


class IdempotencyStatus(StrEnum):
    """State machine for an idempotency ledger reservation."""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_PERMANENT = "failed_permanent"


_PAYMENT_STATUS_SQL = ", ".join(f"'{s.value}'" for s in PaymentStatus)
_WEBHOOK_STATUS_SQL = ", ".join(f"'{s.value}'" for s in WebhookEventStatus)
_IDEMPOTENCY_STATUS_SQL = ", ".join(f"'{s.value}'" for s in IdempotencyStatus)


class PaymentRecord(Base):
    """Canonical state projection for each payment tracked from webhooks.

    Stores ``last_event_occurred_at``, ``last_event_sequence``, and an
    optimistic-locking ``version`` so out-of-order webhook deliveries cannot
    regress a payment to an earlier lifecycle state.
    """

    __tablename__ = "payment_records"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_payment_id",
            name="uq_payment_records_provider_payment_id",
        ),
        CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        CheckConstraint("length(trim(provider)) > 0", name="provider_not_empty"),
        CheckConstraint(
            "length(trim(provider_payment_id)) > 0",
            name="provider_payment_id_not_empty",
        ),
        CheckConstraint("amount_minor >= 0", name="amount_minor_non_negative"),
        CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso_upper",
        ),
        CheckConstraint(
            f"current_status IN ({_PAYMENT_STATUS_SQL})",
            name="current_status_valid",
        ),
        CheckConstraint(
            "last_event_sequence IS NULL OR last_event_sequence >= 0",
            name="last_event_sequence_non_negative",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_payment_records_current_status", "current_status"),
        Index("ix_payment_records_loan_reference", "loan_reference"),
        Index("ix_payment_records_updated_at", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_payment_id: Mapped[str] = mapped_column(String(128), nullable=False)
    loan_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    merchant_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default=DEFAULT_CURRENCY, server_default=DEFAULT_CURRENCY
    )
    current_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=PaymentStatus.PENDING.value,
        server_default=PaymentStatus.PENDING.value,
    )
    last_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_event_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    last_event_occurred_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_event_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    webhook_events: Mapped[list[WebhookEvent]] = relationship(
        "WebhookEvent",
        back_populates="payment_record",
        passive_deletes="all",
    )


class WebhookEvent(Base):
    """Audit log and retry state for each unique incoming webhook event.

    Enforces uniqueness on ``(provider, provider_event_id)`` at the database
    level so duplicate deliveries cannot create duplicate processing rows.
    """

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_webhook_events_provider_event_id",
        ),
        CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        CheckConstraint("length(trim(provider)) > 0", name="provider_not_empty"),
        CheckConstraint(
            "length(trim(provider_event_id)) > 0",
            name="provider_event_id_not_empty",
        ),
        CheckConstraint("length(trim(event_type)) > 0", name="event_type_not_empty"),
        CheckConstraint("length(payload_hash) = 64", name="payload_hash_sha256_len"),
        CheckConstraint("length(trim(raw_payload)) > 0", name="raw_payload_not_empty"),
        CheckConstraint(
            "amount_minor IS NULL OR amount_minor >= 0",
            name="amount_minor_non_negative",
        ),
        CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso_upper",
        ),
        CheckConstraint(
            f"status IN ({_WEBHOOK_STATUS_SQL})",
            name="status_valid",
        ),
        CheckConstraint("processing_attempts >= 0", name="processing_attempts_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        CheckConstraint("duplicate_count >= 0", name="duplicate_count_non_negative"),
        CheckConstraint(
            "provider_event_sequence IS NULL OR provider_event_sequence >= 0",
            name="provider_event_sequence_non_negative",
        ),
        Index("ix_webhook_events_status_next_retry_at", "status", "next_retry_at"),
        Index(
            "ix_webhook_events_provider_payment_event_at",
            "provider",
            "provider_payment_id",
            "provider_event_at",
        ),
        Index("ix_webhook_events_payment_record_id", "payment_record_id"),
        Index("ix_webhook_events_received_at", "received_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payment_record_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("payment_records.id", ondelete="RESTRICT"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload: Mapped[str] = mapped_column(Text, nullable=False)
    signature_header: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default=DEFAULT_CURRENCY, server_default=DEFAULT_CURRENCY
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=WebhookEventStatus.RECEIVED.value,
        server_default=WebhookEventStatus.RECEIVED.value,
    )
    processing_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default="5"
    )
    duplicate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    provider_event_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    provider_event_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    payment_record: Mapped[PaymentRecord | None] = relationship(
        "PaymentRecord",
        back_populates="webhook_events",
    )
    idempotency_entry: Mapped[IdempotencyLedger | None] = relationship(
        "IdempotencyLedger",
        back_populates="webhook_event",
        uselist=False,
        passive_deletes="all",
    )


class IdempotencyLedger(Base):
    """Database-enforced idempotency ledger tied 1:1 to a canonical webhook event.

    Unique constraints on both ``idempotency_key`` and ``webhook_event_id``
    guarantee that concurrent duplicate requests race safely at the database
    layer instead of relying on check-then-insert application code.
    """

    __tablename__ = "idempotency_ledger"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_idempotency_ledger_key"),
        UniqueConstraint(
            "webhook_event_id",
            name="uq_idempotency_ledger_webhook_event_id",
        ),
        CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="idempotency_key_not_empty",
        ),
        CheckConstraint("length(trim(provider)) > 0", name="provider_not_empty"),
        CheckConstraint("length(request_hash) = 64", name="request_hash_sha256_len"),
        CheckConstraint(
            f"status IN ({_IDEMPOTENCY_STATUS_SQL})",
            name="status_valid",
        ),
        CheckConstraint("attempt_count >= 1", name="attempt_count_positive"),
        CheckConstraint(
            "response_status_code IS NULL OR "
            "(response_status_code >= 100 AND response_status_code <= 599)",
            name="response_status_code_http_range",
        ),
        Index("ix_idempotency_ledger_status_locked_until", "status", "locked_until"),
        Index("ix_idempotency_ledger_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    webhook_event_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("webhook_events.id", ondelete="RESTRICT"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=IdempotencyStatus.IN_PROGRESS.value,
        server_default=IdempotencyStatus.IN_PROGRESS.value,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    webhook_event: Mapped[WebhookEvent] = relationship(
        "WebhookEvent",
        back_populates="idempotency_entry",
    )
