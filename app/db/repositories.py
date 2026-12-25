"""Database persistence helpers for atomic webhook event and idempotency ledger writes."""

from __future__ import annotations

import logging

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import IdempotencyLedger, WebhookEvent
from app.db.session import session_scope

logger = logging.getLogger(__name__)

_DUPLICATE_CONSTRAINT_MARKERS = (
    "uq_webhook_events_provider_event_id",
    "uq_idempotency_ledger_key",
    "uq_idempotency_ledger_webhook_event_id",
    "webhook_events.provider, webhook_events.provider_event_id",
    "idempotency_ledger.idempotency_key",
    "idempotency_ledger.webhook_event_id",
)


class DuplicateWebhookEventError(Exception):
    """Raised when a DB uniqueness constraint signals an existing event or ledger key."""


class DatabasePersistenceError(Exception):
    """Raised when persisting or reading webhook/idempotency records fails."""


def _is_duplicate_constraint_error(exc: IntegrityError) -> bool:
    detail = str(exc.orig) if exc.orig is not None else str(exc)
    return any(marker in detail for marker in _DUPLICATE_CONSTRAINT_MARKERS)


def create_webhook_event_with_ledger(
    session_factory: sessionmaker[Session],
    *,
    event_record: WebhookEvent,
    ledger_record: IdempotencyLedger,
) -> tuple[WebhookEvent, IdempotencyLedger]:
    """Atomically insert ``WebhookEvent`` and ``IdempotencyLedger`` in one transaction.

    Executes inserts directly without a pre-insert SELECT so SQLite avoids
    SHARED->RESERVED lock-upgrade deadlocks and PostgreSQL enforces uniqueness
    atomically via unique index locks. Any failure rolls back both records.
    """
    try:
        with session_scope(session_factory) as session:
            session.add(event_record)
            session.flush()
            session.add(ledger_record)
            session.flush()
        return event_record, ledger_record
    except IntegrityError as exc:
        if _is_duplicate_constraint_error(exc):
            raise DuplicateWebhookEventError(
                "A webhook event or idempotency entry with this identity already exists."
            ) from exc
        logger.error("Database integrity error while persisting webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc
    except SQLAlchemyError as exc:
        logger.error("Database persistence error while saving webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc


def get_idempotency_ledger_by_key(
    session_factory: sessionmaker[Session],
    idempotency_key: str,
) -> IdempotencyLedger | None:
    """Fetch an existing idempotency ledger entry by its canonical key."""
    try:
        with session_scope(session_factory) as session:
            return (
                session.query(IdempotencyLedger)
                .filter_by(idempotency_key=idempotency_key)
                .one_or_none()
            )
    except SQLAlchemyError as exc:
        logger.error("Database error while reading idempotency ledger: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc


def get_webhook_event_by_provider_event_id(
    session_factory: sessionmaker[Session],
    *,
    provider: str,
    provider_event_id: str,
) -> WebhookEvent | None:
    """Fetch an existing webhook event by ``(provider, provider_event_id)``."""
    try:
        with session_scope(session_factory) as session:
            return (
                session.query(WebhookEvent)
                .filter_by(provider=provider, provider_event_id=provider_event_id)
                .one_or_none()
            )
    except SQLAlchemyError as exc:
        logger.error("Database error while reading webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to persist webhook event.") from exc
