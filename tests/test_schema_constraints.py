"""Tests for database-level uniqueness, FK, CHECK, and NOT NULL constraints."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    IdempotencyLedger,
    IdempotencyStatus,
    PaymentRecord,
    PaymentStatus,
    WebhookEvent,
    WebhookEventStatus,
)

SHA256_A = "a" * 64
SHA256_B = "b" * 64
EVENT_TIME_1 = datetime(2026, 12, 23, 10, 0, 0, tzinfo=timezone.utc)
EVENT_TIME_2 = datetime(2026, 12, 23, 10, 5, 0, tzinfo=timezone.utc)


def _make_payment(
    provider: str = "razorpay",
    provider_payment_id: str = "pay_001",
    amount_minor: int = 125050,
    **overrides: object,
) -> PaymentRecord:
    data: dict[str, object] = {
        "provider": provider,
        "provider_payment_id": provider_payment_id,
        "loan_reference": "LN-SHOP-001",
        "merchant_reference": "SHOP-001",
        "amount_minor": amount_minor,
        "currency": "INR",
        "current_status": PaymentStatus.PENDING.value,
    }
    data.update(overrides)
    return PaymentRecord(**data)


def _make_event(
    provider: str = "razorpay",
    provider_event_id: str = "evt_001",
    payment_record_id: str | None = None,
    **overrides: object,
) -> WebhookEvent:
    data: dict[str, object] = {
        "provider": provider,
        "provider_event_id": provider_event_id,
        "provider_payment_id": "pay_001",
        "payment_record_id": payment_record_id,
        "event_type": "payment.captured",
        "payload_hash": SHA256_A,
        "raw_payload": '{"event":"payment.captured","amount":125050}',
        "amount_minor": 125050,
        "currency": "INR",
        "status": WebhookEventStatus.RECEIVED.value,
        "provider_event_at": EVENT_TIME_1,
    }
    data.update(overrides)
    return WebhookEvent(**data)


def _make_ledger(
    webhook_event_id: str,
    idempotency_key: str = "razorpay:evt_001",
    **overrides: object,
) -> IdempotencyLedger:
    data: dict[str, object] = {
        "idempotency_key": idempotency_key,
        "webhook_event_id": webhook_event_id,
        "provider": "razorpay",
        "request_hash": SHA256_A,
        "status": IdempotencyStatus.IN_PROGRESS.value,
        "attempt_count": 1,
    }
    data.update(overrides)
    return IdempotencyLedger(**data)


def test_happy_path_full_graph_and_out_of_order_timeline(db_session: Session) -> None:
    payment = _make_payment(
        current_status=PaymentStatus.CAPTURED.value,
        last_event_id="evt_captured",
        last_event_type="payment.captured",
        last_event_occurred_at=EVENT_TIME_2,
        last_event_sequence=2,
    )
    db_session.add(payment)
    db_session.flush()

    # Later event received first; earlier event received second (out-of-order delivery).
    captured_event = _make_event(
        provider_event_id="evt_captured",
        payment_record_id=payment.id,
        event_type="payment.captured",
        provider_event_at=EVENT_TIME_2,
        provider_event_sequence=2,
        received_at=datetime(2026, 12, 23, 10, 5, 1, tzinfo=timezone.utc),
        status=WebhookEventStatus.PROCESSED.value,
    )
    late_authorized_event = _make_event(
        provider_event_id="evt_authorized",
        payment_record_id=payment.id,
        event_type="payment.authorized",
        provider_event_at=EVENT_TIME_1,
        provider_event_sequence=1,
        received_at=datetime(2026, 12, 23, 10, 5, 10, tzinfo=timezone.utc),
        status=WebhookEventStatus.IGNORED_OUT_OF_ORDER.value,
    )
    db_session.add_all([captured_event, late_authorized_event])
    db_session.flush()

    db_session.add(_make_ledger(captured_event.id, idempotency_key="razorpay:evt_captured"))
    db_session.add(_make_ledger(late_authorized_event.id, idempotency_key="razorpay:evt_authorized"))
    db_session.commit()

    ordered_events = (
        db_session.query(WebhookEvent)
        .filter_by(provider="razorpay", provider_payment_id="pay_001")
        .order_by(WebhookEvent.provider_event_at.asc())
        .all()
    )
    assert [e.provider_event_id for e in ordered_events] == ["evt_authorized", "evt_captured"]


def test_unique_payment_provider_and_id(db_session: Session) -> None:
    db_session.add(_make_payment(provider="razorpay", provider_payment_id="pay_dup"))
    db_session.commit()

    db_session.add(_make_payment(provider="razorpay", provider_payment_id="pay_dup"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Same payment ID under a different provider is permitted.
    db_session.add(_make_payment(provider="cashfree", provider_payment_id="pay_dup"))
    db_session.commit()


def test_unique_webhook_provider_event_id(db_session: Session) -> None:
    db_session.add(_make_event(provider="razorpay", provider_event_id="evt_dup"))
    db_session.commit()

    db_session.add(
        _make_event(provider="razorpay", provider_event_id="evt_dup", payload_hash=SHA256_B)
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Same event ID from a different provider is distinct.
    db_session.add(_make_event(provider="cashfree", provider_event_id="evt_dup"))
    db_session.commit()


def test_unique_idempotency_key_and_unique_webhook_link(db_session: Session) -> None:
    evt1 = _make_event(provider_event_id="evt_1")
    evt2 = _make_event(provider_event_id="evt_2")
    db_session.add_all([evt1, evt2])
    db_session.flush()

    db_session.add(_make_ledger(evt1.id, idempotency_key="key_same"))
    db_session.commit()

    # Duplicate idempotency_key rejected even for a different webhook_event_id.
    db_session.add(_make_ledger(evt2.id, idempotency_key="key_same"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Duplicate webhook_event_id rejected even with a different idempotency_key (1:1 invariant).
    db_session.add(_make_ledger(evt1.id, idempotency_key="key_other"))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_foreign_key_and_restrict_delete_enforced(db_session: Session) -> None:
    # Invalid FK on webhook_events
    db_session.add(_make_event(payment_record_id="non-existent-payment-id"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Invalid FK on idempotency_ledger
    db_session.add(_make_ledger(webhook_event_id="non-existent-event-id"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # ON DELETE RESTRICT protects financial audit history
    payment = _make_payment()
    db_session.add(payment)
    db_session.flush()
    event = _make_event(payment_record_id=payment.id)
    db_session.add(event)
    db_session.flush()
    db_session.add(_make_ledger(event.id))
    db_session.commit()

    db_session.delete(event)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    db_session.delete(payment)
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_minor": -1},
        {"currency": "inr"},
        {"currency": "RUPEE"},
        {"current_status": "bogus_status"},
        {"provider": "   "},
        {"provider_payment_id": ""},
        {"last_event_sequence": -5},
        {"version": 0},
    ],
)
def test_payment_record_check_constraints(
    db_session: Session, overrides: dict[str, object]
) -> None:
    db_session.add(_make_payment(**overrides))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "unknown"},
        {"payload_hash": "short"},
        {"raw_payload": "   "},
        {"event_type": ""},
        {"provider": ""},
        {"provider_event_id": "  "},
        {"amount_minor": -100},
        {"currency": "usd"},
        {"processing_attempts": -1},
        {"max_attempts": 0},
        {"duplicate_count": -1},
        {"provider_event_sequence": -1},
    ],
)
def test_webhook_event_check_constraints(
    db_session: Session, overrides: dict[str, object]
) -> None:
    db_session.add(_make_event(**overrides))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "invalid"},
        {"idempotency_key": "   "},
        {"provider": ""},
        {"request_hash": "abc"},
        {"attempt_count": 0},
        {"response_status_code": 99},
        {"response_status_code": 600},
    ],
)
def test_idempotency_ledger_check_constraints(
    db_session: Session, overrides: dict[str, object]
) -> None:
    event = _make_event()
    db_session.add(event)
    db_session.flush()

    db_session.add(_make_ledger(event.id, **overrides))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize("missing_field", ["provider", "provider_payment_id", "amount_minor"])
def test_payment_record_required_fields(db_session: Session, missing_field: str) -> None:
    db_session.add(_make_payment(**{missing_field: None}))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    "missing_field",
    ["provider", "provider_event_id", "event_type", "payload_hash", "raw_payload", "provider_event_at"],
)
def test_webhook_event_required_fields(db_session: Session, missing_field: str) -> None:
    db_session.add(_make_event(**{missing_field: None}))
    with pytest.raises(IntegrityError):
        db_session.flush()


@pytest.mark.parametrize(
    "missing_field",
    ["idempotency_key", "webhook_event_id", "provider", "request_hash"],
)
def test_idempotency_ledger_required_fields(db_session: Session, missing_field: str) -> None:
    event = _make_event()
    db_session.add(event)
    db_session.flush()

    ledger = _make_ledger(event.id)
    setattr(ledger, missing_field, None)
    db_session.add(ledger)
    with pytest.raises(IntegrityError):
        db_session.flush()
