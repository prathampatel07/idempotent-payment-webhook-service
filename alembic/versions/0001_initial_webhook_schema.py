"""Create payment_records, webhook_events, and idempotency_ledger tables.

Revision ID: 0001_initial_webhook_schema
Revises: None
Create Date: 2026-12-23 19:45:00+05:30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_initial_webhook_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PAYMENT_STATUS_CHECK = (
    "current_status IN ("
    "'pending', 'authorized', 'captured', 'failed', "
    "'refund_pending', 'partially_refunded', 'refunded', 'disputed'"
    ")"
)
_WEBHOOK_STATUS_CHECK = (
    "status IN ("
    "'received', 'processing', 'processed', "
    "'ignored_out_of_order', 'failed', 'dead_letter'"
    ")"
)
_IDEMPOTENCY_STATUS_CHECK = (
    "status IN ('in_progress', 'completed', 'failed_retryable', 'failed_permanent')"
)


def upgrade() -> None:
    # 1. Canonical payment records (parent table for webhook_events)
    op.create_table(
        "payment_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("provider_payment_id", sa.String(length=128), nullable=False),
        sa.Column("loan_reference", sa.String(length=64), nullable=True),
        sa.Column("merchant_reference", sa.String(length=64), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("current_status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("last_event_id", sa.String(length=128), nullable=True),
        sa.Column("last_event_type", sa.String(length=100), nullable=True),
        sa.Column("last_event_occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_event_sequence", sa.BigInteger(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_payment_records"),
        sa.UniqueConstraint(
            "provider",
            "provider_payment_id",
            name="uq_payment_records_provider_payment_id",
        ),
        sa.CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="provider_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(provider_payment_id)) > 0",
            name="provider_payment_id_not_empty",
        ),
        sa.CheckConstraint(
            "amount_minor >= 0",
            name="amount_minor_non_negative",
        ),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso_upper",
        ),
        sa.CheckConstraint(
            _PAYMENT_STATUS_CHECK,
            name="current_status_valid",
        ),
        sa.CheckConstraint(
            "last_event_sequence IS NULL OR last_event_sequence >= 0",
            name="last_event_sequence_non_negative",
        ),
        sa.CheckConstraint("version >= 1", name="version_positive"),
    )
    op.create_index("ix_payment_records_current_status", "payment_records", ["current_status"])
    op.create_index("ix_payment_records_loan_reference", "payment_records", ["loan_reference"])
    op.create_index("ix_payment_records_updated_at", "payment_records", ["updated_at"])

    # 2. Incoming webhook events (audit log, retry tracking, out-of-order metadata)
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("provider_event_id", sa.String(length=128), nullable=False),
        sa.Column("provider_payment_id", sa.String(length=128), nullable=True),
        sa.Column("payment_record_id", sa.String(length=36), nullable=True),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("raw_payload", sa.Text(), nullable=False),
        sa.Column("signature_header", sa.String(length=512), nullable=True),
        sa.Column("signature_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("status", sa.String(length=32), server_default="received", nullable=False),
        sa.Column("processing_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="5", nullable=False),
        sa.Column("duplicate_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider_event_sequence", sa.BigInteger(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_webhook_events"),
        sa.ForeignKeyConstraint(
            ["payment_record_id"],
            ["payment_records.id"],
            name="fk_webhook_events_payment_record_id_payment_records",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_webhook_events_provider_event_id",
        ),
        sa.CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="provider_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(provider_event_id)) > 0",
            name="provider_event_id_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(event_type)) > 0",
            name="event_type_not_empty",
        ),
        sa.CheckConstraint(
            "length(payload_hash) = 64",
            name="payload_hash_sha256_len",
        ),
        sa.CheckConstraint(
            "length(trim(raw_payload)) > 0",
            name="raw_payload_not_empty",
        ),
        sa.CheckConstraint(
            "amount_minor IS NULL OR amount_minor >= 0",
            name="amount_minor_non_negative",
        ),
        sa.CheckConstraint(
            "length(currency) = 3 AND currency = upper(currency)",
            name="currency_iso_upper",
        ),
        sa.CheckConstraint(_WEBHOOK_STATUS_CHECK, name="status_valid"),
        sa.CheckConstraint(
            "processing_attempts >= 0",
            name="processing_attempts_non_negative",
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name="max_attempts_positive",
        ),
        sa.CheckConstraint(
            "duplicate_count >= 0",
            name="duplicate_count_non_negative",
        ),
        sa.CheckConstraint(
            "provider_event_sequence IS NULL OR provider_event_sequence >= 0",
            name="provider_event_sequence_non_negative",
        ),
    )
    op.create_index(
        "ix_webhook_events_status_next_retry_at",
        "webhook_events",
        ["status", "next_retry_at"],
    )
    op.create_index(
        "ix_webhook_events_provider_payment_event_at",
        "webhook_events",
        ["provider", "provider_payment_id", "provider_event_at"],
    )
    op.create_index("ix_webhook_events_payment_record_id", "webhook_events", ["payment_record_id"])
    op.create_index("ix_webhook_events_received_at", "webhook_events", ["received_at"])

    # 3. Database-enforced idempotency ledger (1:1 with webhook_events)
    op.create_table(
        "idempotency_ledger",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("webhook_event_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="in_progress", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("response_status_code", sa.Integer(), nullable=True),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_idempotency_ledger"),
        sa.ForeignKeyConstraint(
            ["webhook_event_id"],
            ["webhook_events.id"],
            name="fk_idempotency_ledger_webhook_event_id_webhook_events",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_idempotency_ledger_key"),
        sa.UniqueConstraint(
            "webhook_event_id",
            name="uq_idempotency_ledger_webhook_event_id",
        ),
        sa.CheckConstraint("length(trim(id)) > 0", name="id_not_empty"),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="idempotency_key_not_empty",
        ),
        sa.CheckConstraint(
            "length(trim(provider)) > 0",
            name="provider_not_empty",
        ),
        sa.CheckConstraint(
            "length(request_hash) = 64",
            name="request_hash_sha256_len",
        ),
        sa.CheckConstraint(_IDEMPOTENCY_STATUS_CHECK, name="status_valid"),
        sa.CheckConstraint(
            "attempt_count >= 1",
            name="attempt_count_positive",
        ),
        sa.CheckConstraint(
            "response_status_code IS NULL OR "
            "(response_status_code >= 100 AND response_status_code <= 599)",
            name="response_status_code_http_range",
        ),
    )
    op.create_index(
        "ix_idempotency_ledger_status_locked_until",
        "idempotency_ledger",
        ["status", "locked_until"],
    )
    op.create_index("ix_idempotency_ledger_expires_at", "idempotency_ledger", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_idempotency_ledger_expires_at", table_name="idempotency_ledger")
    op.drop_index("ix_idempotency_ledger_status_locked_until", table_name="idempotency_ledger")
    op.drop_table("idempotency_ledger")

    op.drop_index("ix_webhook_events_received_at", table_name="webhook_events")
    op.drop_index("ix_webhook_events_payment_record_id", table_name="webhook_events")
    op.drop_index("ix_webhook_events_provider_payment_event_at", table_name="webhook_events")
    op.drop_index("ix_webhook_events_status_next_retry_at", table_name="webhook_events")
    op.drop_table("webhook_events")

    op.drop_index("ix_payment_records_updated_at", table_name="payment_records")
    op.drop_index("ix_payment_records_loan_reference", table_name="payment_records")
    op.drop_index("ix_payment_records_current_status", table_name="payment_records")
    op.drop_table("payment_records")
