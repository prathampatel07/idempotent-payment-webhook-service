"""Idempotency ledger reservation, duplicate replay, and mismatch detection."""

from __future__ import annotations

import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from fastapi import status
from sqlalchemy.orm import Session, sessionmaker

from app.core.locale import utc_now
from app.db.models import (
    IdempotencyLedger,
    IdempotencyStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from app.db.repositories import (
    DuplicateWebhookEventError,
    create_webhook_event_with_ledger,
    get_idempotency_ledger_by_key,
    get_webhook_event_by_provider_event_id,
)
from app.schemas.webhook import (
    PaymentWebhookPayload,
    WebhookEventSummary,
    WebhookIngestResponse,
)

logger = logging.getLogger(__name__)


class IdempotencyOutcome(StrEnum):
    """Result classification for idempotent webhook ingestion."""

    CREATED = "created"
    REPLAYED = "replayed"


@dataclass(frozen=True)
class IdempotencyIngestionResult:
    """Outcome and HTTP response payload produced by idempotent ingestion."""

    outcome: IdempotencyOutcome
    status_code: int
    response_body: str
    event_id: str
    idempotency_key: str

    @property
    def is_duplicate(self) -> bool:
        return self.outcome == IdempotencyOutcome.REPLAYED


class IdempotencyConflictError(Exception):
    """Base conflict error raised when a duplicate key cannot be safely replayed."""

    code: str = "idempotency_conflict"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message


class IdempotencyPayloadMismatchError(IdempotencyConflictError):
    """Raised when the same ``(provider, event_id)`` arrives with a different payload hash."""

    code = "idempotency_payload_mismatch"


class IdempotencyInProgressError(IdempotencyConflictError):
    """Raised when an identical event is still actively reserved without a stored response."""

    code = "idempotency_in_progress"


def build_idempotency_key(provider: str, provider_event_id: str) -> str:
    """Derive a collision-free canonical idempotency key from ``provider + provider_event_id``.

    ``PaymentWebhookPayload`` constrains ``provider`` to lowercase ``[a-z0-9_.-]``,
    so ``:`` cannot appear inside ``provider``, making ``<provider>:<event_id>``
    injective across all valid provider and event ID combinations.
    """
    normalized_provider = provider.strip().lower()
    normalized_event_id = provider_event_id.strip()
    if not normalized_provider or not normalized_event_id:
        raise ValueError("Both provider and provider_event_id must be non-empty.")
    if ":" in normalized_provider:
        raise ValueError("provider identifier must not contain ':'.")
    return f"{normalized_provider}:{normalized_event_id}"


def _resolve_existing_ledger(
    existing: IdempotencyLedger,
    *,
    payload_hash: str,
) -> IdempotencyIngestionResult:
    hashes_match = hmac.compare_digest(
        existing.request_hash.encode("ascii"),
        payload_hash.encode("ascii"),
    )
    if not hashes_match:
        logger.warning(
            "Idempotency payload mismatch detected provider=%s ledger_id=%s",
            existing.provider,
            existing.id,
        )
        raise IdempotencyPayloadMismatchError(
            "A webhook event with this provider and event_id has already been received "
            "with a different payload."
        )

    if existing.status == IdempotencyStatus.IN_PROGRESS.value:
        raise IdempotencyInProgressError(
            "This webhook event is currently being processed; retry shortly."
        )

    if (
        existing.status
        in {
            IdempotencyStatus.COMPLETED.value,
            IdempotencyStatus.FAILED_RETRYABLE.value,
            IdempotencyStatus.FAILED_PERMANENT.value,
        }
        and existing.response_status_code is not None
        and existing.response_body is not None
    ):
        logger.info(
            "Replaying stored response for duplicate webhook event provider=%s ledger_id=%s",
            existing.provider,
            existing.id,
        )
        return IdempotencyIngestionResult(
            outcome=IdempotencyOutcome.REPLAYED,
            status_code=existing.response_status_code,
            response_body=existing.response_body,
            event_id=existing.webhook_event_id,
            idempotency_key=existing.idempotency_key,
        )

    raise IdempotencyConflictError(
        "Existing idempotency entry cannot be replayed.",
        code="idempotency_state_conflict",
    )


def ingest_webhook_idempotently(
    session_factory: sessionmaker[Session],
    *,
    payload: PaymentWebhookPayload,
    raw_body_text: str,
    payload_hash: str,
    redacted_signature: str | None,
    max_attempts: int,
    retention_days: int,
) -> IdempotencyIngestionResult:
    """Atomically record a first-time webhook or replay/reject duplicates safely."""
    idempotency_key = build_idempotency_key(payload.provider, payload.event_id)

    # Retry at most once only if a competing concurrent transaction caused a unique
    # collision and then rolled back before committing.
    for attempt in range(2):
        now = utc_now()
        event_id = str(uuid.uuid4())
        event_record = WebhookEvent(
            id=event_id,
            provider=payload.provider,
            provider_event_id=payload.event_id,
            provider_payment_id=payload.payment_id,
            payment_record_id=None,
            event_type=payload.event_type,
            payload_hash=payload_hash,
            raw_payload=raw_body_text,
            signature_header=redacted_signature,
            signature_verified=True,
            amount_minor=payload.amount_minor,
            currency=payload.currency,
            status=WebhookEventStatus.RECEIVED.value,
            processing_attempts=0,
            max_attempts=max_attempts,
            duplicate_count=0,
            provider_event_at=payload.occurred_at,
            provider_event_sequence=payload.event_sequence,
            received_at=now,
            created_at=now,
            updated_at=now,
        )

        response_envelope = WebhookIngestResponse(
            event=WebhookEventSummary.from_model(event_record)
        )
        response_status = status.HTTP_202_ACCEPTED
        response_body = response_envelope.model_dump_json()

        ledger_record = IdempotencyLedger(
            id=str(uuid.uuid4()),
            idempotency_key=idempotency_key,
            webhook_event_id=event_id,
            provider=payload.provider,
            request_hash=payload_hash,
            status=IdempotencyStatus.COMPLETED.value,
            attempt_count=1,
            response_status_code=response_status,
            response_body=response_body,
            expires_at=now + timedelta(days=retention_days),
            first_seen_at=now,
            last_seen_at=now,
            completed_at=now,
            created_at=now,
            updated_at=now,
        )

        try:
            create_webhook_event_with_ledger(
                session_factory,
                event_record=event_record,
                ledger_record=ledger_record,
            )
            return IdempotencyIngestionResult(
                outcome=IdempotencyOutcome.CREATED,
                status_code=response_status,
                response_body=response_body,
                event_id=event_id,
                idempotency_key=idempotency_key,
            )
        except DuplicateWebhookEventError as exc:
            existing_ledger = get_idempotency_ledger_by_key(session_factory, idempotency_key)
            if existing_ledger is not None:
                return _resolve_existing_ledger(existing_ledger, payload_hash=payload_hash)

            existing_event = get_webhook_event_by_provider_event_id(
                session_factory,
                provider=payload.provider,
                provider_event_id=payload.event_id,
            )
            if existing_event is not None:
                raise IdempotencyConflictError(
                    "A webhook event with this provider and event_id exists without an idempotency record.",
                    code="duplicate_webhook_event",
                ) from exc

            if attempt == 1:
                raise IdempotencyConflictError(
                    "Concurrent duplicate resolution failed; retry request.",
                    code="idempotency_conflict",
                ) from exc

    raise AssertionError("Unreachable idempotency loop termination.")
