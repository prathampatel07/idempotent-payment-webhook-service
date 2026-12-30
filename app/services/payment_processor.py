"""Transactional payment event processor, out-of-order guard, and retry handler."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.locale import utc_now
from app.db.models import (
    IdempotencyLedger,
    IdempotencyStatus,
    PaymentRecord,
    PaymentStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from app.db.repositories import DatabasePersistenceError
from app.db.session import session_scope

logger = logging.getLogger(__name__)

_EVENT_TO_PAYMENT_STATUS: dict[str, PaymentStatus] = {
    "payment.created": PaymentStatus.PENDING,
    "payment.pending": PaymentStatus.PENDING,
    "payment.authorized": PaymentStatus.AUTHORIZED,
    "payment.captured": PaymentStatus.CAPTURED,
    "payment.succeeded": PaymentStatus.CAPTURED,
    "payment.paid": PaymentStatus.CAPTURED,
    "payment.failed": PaymentStatus.FAILED,
    "refund.pending": PaymentStatus.REFUND_PENDING,
    "refund.initiated": PaymentStatus.REFUND_PENDING,
    "refund.partially_processed": PaymentStatus.PARTIALLY_REFUNDED,
    "payment.partially_refunded": PaymentStatus.PARTIALLY_REFUNDED,
    "refund.processed": PaymentStatus.REFUNDED,
    "refund.succeeded": PaymentStatus.REFUNDED,
    "payment.refunded": PaymentStatus.REFUNDED,
    "payment.disputed": PaymentStatus.DISPUTED,
    "dispute.created": PaymentStatus.DISPUTED,
}

_STATUS_RANK: dict[str, int] = {
    PaymentStatus.PENDING.value: 1,
    PaymentStatus.AUTHORIZED.value: 2,
    PaymentStatus.FAILED.value: 3,
    PaymentStatus.CAPTURED.value: 4,
    PaymentStatus.REFUND_PENDING.value: 5,
    PaymentStatus.PARTIALLY_REFUNDED.value: 6,
    PaymentStatus.REFUNDED.value: 7,
    PaymentStatus.DISPUTED.value: 8,
}


class ProcessingOutcome(StrEnum):
    """Classification of a webhook processing attempt."""

    PROCESSED = "processed"
    IGNORED_OUT_OF_ORDER = "ignored_out_of_order"
    FAILED_RETRYABLE = "failed_retryable"
    DEAD_LETTER = "dead_letter"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ProcessingResult:
    """Result summary returned by payment event processing."""

    outcome: ProcessingOutcome
    webhook_event_id: str
    event_status: str
    payment_record_id: str | None
    payment_status: str | None
    attempts: int


class WebhookEventNotFoundError(Exception):
    """Raised when attempting to process a non-existent webhook event ID."""


class RetryableProcessingError(Exception):
    """Raised when transient downstream or concurrency failure should trigger retry."""

    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code[:64]
        self.safe_message = safe_message[:500]


class PermanentProcessingError(Exception):
    """Raised when a malformed or unsupported event cannot succeed on retry."""

    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code[:64]
        self.safe_message = safe_message[:500]


def _extract_optional_reference(raw_payload: str, field_name: str) -> str | None:
    try:
        parsed = json.loads(raw_payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    data = parsed.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get(field_name)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped[:64]


def _is_out_of_order(
    payment: PaymentRecord,
    *,
    event_at: datetime,
    event_sequence: int | None,
    target_status: PaymentStatus,
) -> bool:
    """Return True if the incoming event is older than or regresses applied payment state."""
    current_rank = _STATUS_RANK[payment.current_status]
    target_rank = _STATUS_RANK[target_status.value]

    if payment.last_event_occurred_at is None:
        return False

    if event_at < payment.last_event_occurred_at:
        return True

    if event_at == payment.last_event_occurred_at:
        if event_sequence is not None and payment.last_event_sequence is not None:
            if event_sequence <= payment.last_event_sequence:
                return True
        elif target_rank <= current_rank:
            return True

    if target_rank <= current_rank:
        return True

    return False


def _get_or_create_payment_record(
    session: Session,
    *,
    event: WebhookEvent,
    initial_status: PaymentStatus,
    now: datetime,
) -> tuple[PaymentRecord, bool]:
    """Fetch existing ``PaymentRecord`` or create one safely under concurrent races."""
    assert event.provider_payment_id is not None
    assert event.amount_minor is not None

    stmt = select(PaymentRecord).where(
        PaymentRecord.provider == event.provider,
        PaymentRecord.provider_payment_id == event.provider_payment_id,
    )
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()

    existing = session.execute(stmt).scalar_one_or_none()
    if existing is not None:
        return existing, False

    loan_ref = _extract_optional_reference(event.raw_payload, "loan_reference")
    merchant_ref = _extract_optional_reference(event.raw_payload, "merchant_reference")

    candidate = PaymentRecord(
        id=str(uuid.uuid4()),
        provider=event.provider,
        provider_payment_id=event.provider_payment_id,
        loan_reference=loan_ref,
        merchant_reference=merchant_ref,
        amount_minor=event.amount_minor,
        currency=event.currency,
        current_status=initial_status.value,
        last_event_id=event.provider_event_id,
        last_event_type=event.event_type,
        last_event_occurred_at=event.provider_event_at,
        last_event_sequence=event.provider_event_sequence,
        version=1,
        created_at=now,
        updated_at=now,
    )

    try:
        with session.begin_nested():
            session.add(candidate)
            session.flush()
        return candidate, True
    except IntegrityError:
        # Another concurrent transaction inserted the same (provider, provider_payment_id).
        reloaded = session.execute(stmt).scalar_one()
        return reloaded, False


def _record_processing_failure(
    session_factory: sessionmaker[Session],
    *,
    event_id: str,
    error_code: str,
    safe_message: str,
    force_dead_letter: bool,
) -> ProcessingResult:
    """Persist retry backoff or dead-letter transition after a rolled-back attempt."""
    now = utc_now()
    try:
        with session_scope(session_factory) as session:
            event = session.execute(
                select(WebhookEvent).where(WebhookEvent.id == event_id)
            ).scalar_one_or_none()
            if event is None:
                raise WebhookEventNotFoundError(f"WebhookEvent {event_id} not found.")

            attempts = event.processing_attempts + 1
            is_dead_letter = force_dead_letter or attempts >= event.max_attempts

            event.processing_attempts = attempts
            event.last_error_code = error_code[:64]
            event.last_error_message = safe_message[:500]
            event.updated_at = now

            if is_dead_letter:
                event.status = WebhookEventStatus.DEAD_LETTER.value
                event.next_retry_at = None
                event.processed_at = now
                outcome = ProcessingOutcome.DEAD_LETTER
            else:
                backoff_seconds = min(300, 2**attempts)
                event.status = WebhookEventStatus.FAILED.value
                event.next_retry_at = now + timedelta(seconds=backoff_seconds)
                outcome = ProcessingOutcome.FAILED_RETRYABLE

            ledger = session.execute(
                select(IdempotencyLedger).where(IdempotencyLedger.webhook_event_id == event.id)
            ).scalar_one_or_none()
            if ledger is not None:
                ledger.attempt_count = max(ledger.attempt_count, attempts)
                ledger.last_error_code = event.last_error_code
                ledger.last_error_message = event.last_error_message
                ledger.last_seen_at = now
                ledger.updated_at = now
                ledger.status = (
                    IdempotencyStatus.FAILED_PERMANENT.value
                    if is_dead_letter
                    else IdempotencyStatus.FAILED_RETRYABLE.value
                )

            return ProcessingResult(
                outcome=outcome,
                webhook_event_id=event.id,
                event_status=event.status,
                payment_record_id=event.payment_record_id,
                payment_status=None,
                attempts=attempts,
            )
    except SQLAlchemyError as exc:
        logger.error("Database error while recording processing failure: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to record webhook processing failure.") from exc


def process_webhook_event(
    session_factory: sessionmaker[Session],
    event_id: str,
    *,
    on_payment_transition: Callable[[WebhookEvent, PaymentRecord], None] | None = None,
) -> ProcessingResult:
    """Process one eligible webhook event atomically with out-of-order and retry safety."""
    now = utc_now()
    try:
        with session_scope(session_factory) as session:
            # Conditional UPDATE acquires SQLite write lock first and prevents duplicate claims.
            claim_res = session.execute(
                update(WebhookEvent)
                .where(
                    WebhookEvent.id == event_id,
                    WebhookEvent.status.in_(
                        [WebhookEventStatus.RECEIVED.value, WebhookEventStatus.FAILED.value]
                    ),
                )
                .values(status=WebhookEventStatus.PROCESSING.value, updated_at=now)
            )
            if claim_res.rowcount == 0:
                existing = session.execute(
                    select(WebhookEvent).where(WebhookEvent.id == event_id)
                ).scalar_one_or_none()
                if existing is None:
                    raise WebhookEventNotFoundError(f"WebhookEvent {event_id} not found.")
                return ProcessingResult(
                    outcome=ProcessingOutcome.SKIPPED,
                    webhook_event_id=existing.id,
                    event_status=existing.status,
                    payment_record_id=existing.payment_record_id,
                    payment_status=None,
                    attempts=existing.processing_attempts,
                )

            event = session.execute(
                select(WebhookEvent).where(WebhookEvent.id == event_id)
            ).scalar_one()

            target_status = _EVENT_TO_PAYMENT_STATUS.get(event.event_type.lower())
            if target_status is None:
                raise PermanentProcessingError(
                    "unsupported_event_type",
                    f"Unsupported payment webhook event_type: {event.event_type}",
                )
            if not event.provider_payment_id or event.amount_minor is None:
                raise PermanentProcessingError(
                    "missing_payment_attributes",
                    "Webhook event lacks payment_id or amount_minor required for processing.",
                )

            payment, created = _get_or_create_payment_record(
                session,
                event=event,
                initial_status=target_status,
                now=now,
            )

            if on_payment_transition is not None:
                on_payment_transition(event, payment)

            attempts = event.processing_attempts + 1
            if not created and _is_out_of_order(
                payment,
                event_at=event.provider_event_at,
                event_sequence=event.provider_event_sequence,
                target_status=target_status,
            ):
                event.payment_record_id = payment.id
                event.status = WebhookEventStatus.IGNORED_OUT_OF_ORDER.value
                event.processing_attempts = attempts
                event.processed_at = now
                event.next_retry_at = None
                event.last_error_code = None
                event.last_error_message = None
                event.updated_at = now
                outcome = ProcessingOutcome.IGNORED_OUT_OF_ORDER
                final_payment_status = payment.current_status
            else:
                if not created:
                    loan_ref = payment.loan_reference or _extract_optional_reference(
                        event.raw_payload, "loan_reference"
                    )
                    merchant_ref = payment.merchant_reference or _extract_optional_reference(
                        event.raw_payload, "merchant_reference"
                    )
                    expected_version = payment.version
                    update_res = session.execute(
                        update(PaymentRecord)
                        .where(
                            PaymentRecord.id == payment.id,
                            PaymentRecord.version == expected_version,
                        )
                        .values(
                            current_status=target_status.value,
                            loan_reference=loan_ref,
                            merchant_reference=merchant_ref,
                            last_event_id=event.provider_event_id,
                            last_event_type=event.event_type,
                            last_event_occurred_at=event.provider_event_at,
                            last_event_sequence=event.provider_event_sequence,
                            version=expected_version + 1,
                            updated_at=now,
                        )
                    )
                    if update_res.rowcount != 1:
                        raise RetryableProcessingError(
                            "optimistic_lock_conflict",
                            "Concurrent payment state modification detected; retrying.",
                        )
                    final_payment_status = target_status.value
                else:
                    final_payment_status = payment.current_status

                event.payment_record_id = payment.id
                event.status = WebhookEventStatus.PROCESSED.value
                event.processing_attempts = attempts
                event.processed_at = now
                event.next_retry_at = None
                event.last_error_code = None
                event.last_error_message = None
                event.updated_at = now
                outcome = ProcessingOutcome.PROCESSED

            ledger = session.execute(
                select(IdempotencyLedger).where(IdempotencyLedger.webhook_event_id == event.id)
            ).scalar_one_or_none()
            if ledger is not None:
                ledger.status = IdempotencyStatus.COMPLETED.value
                ledger.attempt_count = max(ledger.attempt_count, attempts)
                ledger.last_error_code = None
                ledger.last_error_message = None
                ledger.last_seen_at = now
                ledger.completed_at = ledger.completed_at or now
                ledger.updated_at = now

            logger.info(
                "Webhook event processed event_id=%s outcome=%s payment_id=%s payment_status=%s",
                event.id,
                outcome.value,
                payment.id,
                final_payment_status,
            )
            return ProcessingResult(
                outcome=outcome,
                webhook_event_id=event.id,
                event_status=event.status,
                payment_record_id=payment.id,
                payment_status=final_payment_status,
                attempts=attempts,
            )

    except PermanentProcessingError as exc:
        logger.warning("Permanent processing failure event_id=%s code=%s", event_id, exc.code)
        return _record_processing_failure(
            session_factory,
            event_id=event_id,
            error_code=exc.code,
            safe_message=exc.safe_message,
            force_dead_letter=True,
        )
    except RetryableProcessingError as exc:
        logger.warning("Retryable processing failure event_id=%s code=%s", event_id, exc.code)
        return _record_processing_failure(
            session_factory,
            event_id=event_id,
            error_code=exc.code,
            safe_message=exc.safe_message,
            force_dead_letter=False,
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error while processing webhook event_id=%s type=%s",
            event_id,
            type(exc).__name__,
        )
        return _record_processing_failure(
            session_factory,
            event_id=event_id,
            error_code="database_processing_error",
            safe_message="Transient database failure during webhook processing.",
            force_dead_letter=False,
        )


def process_pending_webhook_events(
    session_factory: sessionmaker[Session],
    *,
    limit: int = 50,
    due_before: datetime | None = None,
    on_payment_transition: Callable[[WebhookEvent, PaymentRecord], None] | None = None,
) -> list[ProcessingResult]:
    """Process due ``received`` and retryable ``failed`` webhook events in chronological order."""
    cutoff = due_before or utc_now()
    try:
        with session_scope(session_factory) as session:
            due_ids = list(
                session.execute(
                    select(WebhookEvent.id)
                    .where(
                        or_(
                            WebhookEvent.status == WebhookEventStatus.RECEIVED.value,
                            (
                                (WebhookEvent.status == WebhookEventStatus.FAILED.value)
                                & or_(
                                    WebhookEvent.next_retry_at.is_(None),
                                    WebhookEvent.next_retry_at <= cutoff,
                                )
                            ),
                        )
                    )
                    .order_by(
                        WebhookEvent.provider_event_at.asc(),
                        WebhookEvent.received_at.asc(),
                        WebhookEvent.id.asc(),
                    )
                    .limit(limit)
                ).scalars()
            )
    except SQLAlchemyError as exc:
        logger.error("Database error while polling pending webhook events: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to poll pending webhook events.") from exc

    return [
        process_webhook_event(
            session_factory,
            event_id,
            on_payment_transition=on_payment_transition,
        )
        for event_id in due_ids
    ]
