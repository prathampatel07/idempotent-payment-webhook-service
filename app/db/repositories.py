"""Database persistence helpers for authenticated webhook events."""

from __future__ import annotations

import logging

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.locale import utc_now
from app.db.models import WebhookEvent, WebhookEventStatus
from app.db.session import session_scope
from app.schemas.webhook import PaymentWebhookPayload

logger = logging.getLogger(__name__)


class DuplicateWebhookEventError(Exception):
    """Raised when ``(provider, provider_event_id)`` violates DB uniqueness."""


class DatabasePersistenceError(Exception):
    """Raised when persisting a webhook event fails due to database errors."""


def _is_duplicate_provider_event_error(exc: IntegrityError) -> bool:
    detail = str(exc.orig) if exc.orig is not None else str(exc)
    return (
        "uq_webhook_events_provider_event_id" in detail
        or "webhook_events.provider, webhook_events.provider_event_id" in detail
    )


def create_authenticated_webhook_event(
    session_factory: sessionmaker[Session],
    *,
    payload: PaymentWebhookPayload,
    raw_body_text: str,
    payload_hash: str,
    redacted_signature: str | None,
    max_attempts: int,
) -> WebhookEvent:
    """Persist a verified webhook event in a single transactional unit of work."""
    now = utc_now()
    event_record = WebhookEvent(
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
    )

    try:
        with session_scope(session_factory) as session:
            session.add(event_record)
            session.flush()
        return event_record
    except IntegrityError as exc:
        if _is_duplicate_provider_event_error(exc):
            logger.warning(
                "Duplicate webhook event rejected by DB constraint provider=%s event_id=%s",
                payload.provider,
                payload.event_id,
            )
            raise DuplicateWebhookEventError(
                "A webhook event with this provider and event_id has already been recorded."
            ) from exc
        logger.error("Database integrity error while persisting webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc
    except SQLAlchemyError as exc:
        logger.error("Database persistence error while saving webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc
