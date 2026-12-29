"""Database persistence helpers for atomic webhook event and idempotency ledger writes."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.db.models import IdempotencyLedger, PaymentRecord, WebhookEvent
from app.db.session import session_scope
from app.schemas.api import PaymentFilterParams, WebhookEventFilterParams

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


def _apply_payment_filters(
    stmt: Select[Any],
    filters: PaymentFilterParams,
) -> Select[Any]:
    if filters.provider is not None:
        stmt = stmt.where(PaymentRecord.provider == filters.provider)
    if filters.status is not None:
        stmt = stmt.where(PaymentRecord.current_status == filters.status.value)
    if filters.loan_reference is not None:
        stmt = stmt.where(PaymentRecord.loan_reference == filters.loan_reference)
    if filters.merchant_reference is not None:
        stmt = stmt.where(PaymentRecord.merchant_reference == filters.merchant_reference)
    if filters.provider_payment_id is not None:
        stmt = stmt.where(PaymentRecord.provider_payment_id == filters.provider_payment_id)
    if filters.currency is not None:
        stmt = stmt.where(PaymentRecord.currency == filters.currency)
    if filters.created_from is not None:
        stmt = stmt.where(PaymentRecord.created_at >= filters.created_from)
    if filters.created_to is not None:
        stmt = stmt.where(PaymentRecord.created_at <= filters.created_to)
    return stmt


def _apply_webhook_event_filters(
    stmt: Select[Any],
    filters: WebhookEventFilterParams,
) -> Select[Any]:
    if filters.provider is not None:
        stmt = stmt.where(WebhookEvent.provider == filters.provider)
    if filters.status is not None:
        stmt = stmt.where(WebhookEvent.status == filters.status.value)
    if filters.event_type is not None:
        stmt = stmt.where(WebhookEvent.event_type == filters.event_type)
    if filters.provider_payment_id is not None:
        stmt = stmt.where(WebhookEvent.provider_payment_id == filters.provider_payment_id)
    if filters.payment_record_id is not None:
        stmt = stmt.where(WebhookEvent.payment_record_id == str(filters.payment_record_id))
    if filters.signature_verified is not None:
        stmt = stmt.where(WebhookEvent.signature_verified == filters.signature_verified)
    if filters.received_from is not None:
        stmt = stmt.where(WebhookEvent.received_at >= filters.received_from)
    if filters.received_to is not None:
        stmt = stmt.where(WebhookEvent.received_at <= filters.received_to)
    return stmt


def list_payment_records(
    session_factory: sessionmaker[Session],
    *,
    filters: PaymentFilterParams,
    limit: int,
    offset: int,
) -> tuple[list[PaymentRecord], int]:
    """Return a filtered, paginated list of payment records and the total match count."""
    try:
        with session_scope(session_factory) as session:
            base_stmt = _apply_payment_filters(select(PaymentRecord), filters)
            total = int(
                session.execute(
                    select(func.count()).select_from(base_stmt.subquery())
                ).scalar_one()
            )
            order_cols = (
                (PaymentRecord.created_at.asc(), PaymentRecord.id.asc())
                if filters.sort_order == "asc"
                else (PaymentRecord.created_at.desc(), PaymentRecord.id.desc())
            )
            rows = list(
                session.execute(
                    base_stmt.order_by(*order_cols).limit(limit).offset(offset)
                ).scalars()
            )
            return rows, total
    except SQLAlchemyError as exc:
        logger.error("Database error while listing payment records: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to retrieve payment records.") from exc


def get_payment_record_by_id(
    session_factory: sessionmaker[Session],
    payment_id: str,
) -> PaymentRecord | None:
    """Fetch a single payment record by its primary key ID."""
    try:
        with session_scope(session_factory) as session:
            return session.execute(
                select(PaymentRecord).where(PaymentRecord.id == payment_id)
            ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("Database error while reading payment record: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to retrieve payment record.") from exc


def list_webhook_events(
    session_factory: sessionmaker[Session],
    *,
    filters: WebhookEventFilterParams,
    limit: int,
    offset: int,
) -> tuple[list[WebhookEvent], int]:
    """Return a filtered, paginated list of webhook events with eager idempotency info."""
    try:
        with session_scope(session_factory) as session:
            filtered_stmt = _apply_webhook_event_filters(select(WebhookEvent), filters)
            total = int(
                session.execute(
                    select(func.count()).select_from(filtered_stmt.subquery())
                ).scalar_one()
            )
            order_cols = (
                (WebhookEvent.received_at.asc(), WebhookEvent.id.asc())
                if filters.sort_order == "asc"
                else (WebhookEvent.received_at.desc(), WebhookEvent.id.desc())
            )
            rows = list(
                session.execute(
                    filtered_stmt.options(selectinload(WebhookEvent.idempotency_entry))
                    .order_by(*order_cols)
                    .limit(limit)
                    .offset(offset)
                ).scalars()
            )
            return rows, total
    except SQLAlchemyError as exc:
        logger.error("Database error while listing webhook events: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to retrieve webhook events.") from exc


def get_webhook_event_by_id(
    session_factory: sessionmaker[Session],
    event_id: str,
) -> WebhookEvent | None:
    """Fetch a single webhook event by its primary key ID with idempotency summary."""
    try:
        with session_scope(session_factory) as session:
            return session.execute(
                select(WebhookEvent)
                .options(selectinload(WebhookEvent.idempotency_entry))
                .where(WebhookEvent.id == event_id)
            ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("Database error while reading webhook event: %s", type(exc).__name__)
        raise DatabasePersistenceError("Unable to retrieve webhook event.") from exc
