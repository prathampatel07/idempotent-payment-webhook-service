"""End-to-end integration, payment processing, retry, out-of-order, concurrency, and security tests."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.locale import utc_now
from app.core.security import SIGNATURE_HEADER_NAME, build_webhook_signature
from app.db.models import (
    IdempotencyLedger,
    IdempotencyStatus,
    PaymentRecord,
    PaymentStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from app.main import create_app
from app.services.payment_processor import (
    ProcessingOutcome,
    RetryableProcessingError,
    process_pending_webhook_events,
    process_webhook_event,
)

E2E_HMAC_KEY = "k9vX2mP7qL4nR8wT1yZ6bC3fH5jK0dA9-e2e"
E2E_FULL_API_KEY = "e2e-full-ops-key-9mP2qL7wR4nV8yZ1cF6h"
E2E_READONLY_KEY = "e2e-audit-only-key-3xK5nQ8wR2tV7yB1zM"
WEBHOOK_ENDPOINT = "/api/v1/webhooks/payments"


@pytest.fixture()
def e2e_app(migrated_engine: Engine) -> Any:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=E2E_HMAC_KEY,
        API_ACCESS_KEY=E2E_FULL_API_KEY,
        API_WEBHOOK_READONLY_KEY=E2E_READONLY_KEY,
        WEBHOOK_MAX_RETRIES=3,
    )
    return create_app(settings=settings, engine=migrated_engine)


@pytest.fixture()
def e2e_client(e2e_app: Any) -> TestClient:
    with TestClient(e2e_app) as client:
        yield client


def _post_signed_webhook(
    client: TestClient,
    payload: dict[str, Any],
    *,
    signature_override: str | None = None,
) -> Any:
    raw_bytes = json.dumps(payload).encode("utf-8")
    sig = (
        signature_override
        if signature_override is not None
        else build_webhook_signature(raw_bytes, E2E_HMAC_KEY)
    )
    return client.post(
        WEBHOOK_ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: sig,
        },
    )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Task 2: Complete 10-step End-to-End Lifecycle
# ---------------------------------------------------------------------------


def test_complete_end_to_end_webhook_processing_and_rest_retrieval(
    e2e_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    payload = {
        "provider": "razorpay",
        "event_id": "evt_e2e_lifecycle_001",
        "event_type": "payment.captured",
        "payment_id": "pay_e2e_lifecycle_001",
        "amount_minor": 1250500,
        "currency": "INR",
        "occurred_at": "2026-12-30T11:45:00+05:30",
        "event_sequence": 2,
        "data": {
            "loan_reference": "LN-KIRANA-900",
            "merchant_reference": "SHOP-KIRANA-900",
            "method": "upi",
        },
    }

    # 1–3. Receive valid webhook -> verify HMAC -> persist WebhookEvent & IdempotencyLedger
    first_ingest = _post_signed_webhook(e2e_client, payload)
    assert first_ingest.status_code == 202
    assert first_ingest.headers["X-Idempotency-Replayed"] == "false"
    event_id = first_ingest.json()["event"]["id"]

    # 4–5. Process the payment event -> create PaymentRecord, link event, update ledger
    proc_result = process_webhook_event(session_factory, event_id)
    assert proc_result.outcome == ProcessingOutcome.PROCESSED
    assert proc_result.event_status == WebhookEventStatus.PROCESSED.value
    assert proc_result.payment_status == PaymentStatus.CAPTURED.value
    assert proc_result.payment_record_id is not None
    payment_id = proc_result.payment_record_id

    # 6–7. Receive the exact same webhook again -> duplicate prevented & original 202 replayed
    dup_ingest = _post_signed_webhook(e2e_client, payload)
    assert dup_ingest.status_code == 202
    assert dup_ingest.headers["X-Idempotency-Replayed"] == "true"
    assert dup_ingest.json() == first_ingest.json()
    assert process_webhook_event(session_factory, event_id).outcome == ProcessingOutcome.SKIPPED

    # 8–10. Retrieve payment & linked events via authenticated REST APIs and verify consistency
    payments_list = e2e_client.get(
        "/api/v1/payments?loan_reference=LN-KIRANA-900",
        headers=_bearer(E2E_FULL_API_KEY),
    )
    assert payments_list.status_code == 200
    assert payments_list.json()["pagination"]["total"] == 1
    assert payments_list.json()["items"][0]["id"] == payment_id

    payment_detail = e2e_client.get(
        f"/api/v1/payments/{payment_id}",
        headers=_bearer(E2E_FULL_API_KEY),
    )
    assert payment_detail.status_code == 200
    p_body = payment_detail.json()
    assert p_body["provider"] == "razorpay"
    assert p_body["provider_payment_id"] == "pay_e2e_lifecycle_001"
    assert p_body["loan_reference"] == "LN-KIRANA-900"
    assert p_body["merchant_reference"] == "SHOP-KIRANA-900"
    assert p_body["amount_minor"] == 1250500
    assert p_body["amount_formatted"] == "₹12,505.00"
    assert p_body["current_status"] == PaymentStatus.CAPTURED.value
    assert p_body["last_event_id"] == "evt_e2e_lifecycle_001"
    assert p_body["last_event_occurred_at_ist"] == "30/12/2026 11:45:00 IST"
    assert p_body["version"] == 1

    linked_events = e2e_client.get(
        f"/api/v1/payments/{payment_id}/events",
        headers=_bearer(E2E_FULL_API_KEY),
    )
    assert linked_events.status_code == 200
    assert linked_events.json()["pagination"]["total"] == 1
    assert linked_events.json()["items"][0]["id"] == event_id
    assert linked_events.json()["items"][0]["status"] == WebhookEventStatus.PROCESSED.value

    event_detail = e2e_client.get(
        f"/api/v1/webhooks/events/{event_id}",
        headers=_bearer(E2E_FULL_API_KEY),
    )
    assert event_detail.status_code == 200
    e_body = event_detail.json()
    assert e_body["payment_record_id"] == payment_id
    assert e_body["status"] == WebhookEventStatus.PROCESSED.value
    assert e_body["processing_attempts"] == 1
    assert e_body["idempotency"]["idempotency_key"] == "razorpay:evt_e2e_lifecycle_001"
    assert e_body["idempotency"]["status"] == IdempotencyStatus.COMPLETED.value

    # Negative E2E checks integrated in same flow: auth failure, scope rejection, bad sig, bad payload
    assert e2e_client.get(f"/api/v1/payments/{payment_id}").status_code == 401
    assert (
        e2e_client.get(
            f"/api/v1/payments/{payment_id}",
            headers=_bearer(E2E_READONLY_KEY),
        ).status_code
        == 403
    )
    assert (
        _post_signed_webhook(
            e2e_client,
            payload,
            signature_override="sha256=" + ("0" * 64),
        ).status_code
        == 401
    )
    assert (
        _post_signed_webhook(
            e2e_client,
            {**payload, "amount_minor": 999999},
        ).status_code
        == 409
    )

    with session_factory() as session:
        assert session.query(PaymentRecord).count() == 1
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1


# ---------------------------------------------------------------------------
# Task 3: Out-of-order, Retry after failure, Dead-letter & Concurrency
# ---------------------------------------------------------------------------


def test_out_of_order_events_never_regress_payment_state_and_advance_forward(
    e2e_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    captured_payload = {
        "provider": "cashfree",
        "event_id": "evt_ooo_captured",
        "event_type": "payment.captured",
        "payment_id": "pay_ooo_001",
        "amount_minor": 500000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:10:00+05:30",
        "event_sequence": 2,
        "data": {"loan_reference": "LN-OOO-01"},
    }
    authorized_late_payload = {
        "provider": "cashfree",
        "event_id": "evt_ooo_authorized_late",
        "event_type": "payment.authorized",
        "payment_id": "pay_ooo_001",
        "amount_minor": 500000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:05:00+05:30",
        "event_sequence": 1,
        "data": {"loan_reference": "LN-OOO-01"},
    }
    refund_payload = {
        "provider": "cashfree",
        "event_id": "evt_ooo_refunded",
        "event_type": "refund.processed",
        "payment_id": "pay_ooo_001",
        "amount_minor": 500000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:20:00+05:30",
        "event_sequence": 3,
        "data": {"loan_reference": "LN-OOO-01"},
    }

    res_cap = _post_signed_webhook(e2e_client, captured_payload)
    res_auth = _post_signed_webhook(e2e_client, authorized_late_payload)
    assert res_cap.status_code == 202
    assert res_auth.status_code == 202

    # Process captured FIRST, then late authorized SECOND.
    r1 = process_webhook_event(session_factory, res_cap.json()["event"]["id"])
    assert r1.outcome == ProcessingOutcome.PROCESSED
    assert r1.payment_status == PaymentStatus.CAPTURED.value
    payment_id = r1.payment_record_id
    assert payment_id is not None

    r2 = process_webhook_event(session_factory, res_auth.json()["event"]["id"])
    assert r2.outcome == ProcessingOutcome.IGNORED_OUT_OF_ORDER
    assert r2.event_status == WebhookEventStatus.IGNORED_OUT_OF_ORDER.value
    assert r2.payment_status == PaymentStatus.CAPTURED.value

    # Verify version and status did NOT regress.
    p_mid = e2e_client.get(f"/api/v1/payments/{payment_id}", headers=_bearer(E2E_FULL_API_KEY)).json()
    assert p_mid["current_status"] == PaymentStatus.CAPTURED.value
    assert p_mid["version"] == 1
    assert p_mid["last_event_id"] == "evt_ooo_captured"

    # Subsequent forward refund event DOES advance state cleanly.
    res_ref = _post_signed_webhook(e2e_client, refund_payload)
    assert res_ref.status_code == 202
    r3 = process_webhook_event(session_factory, res_ref.json()["event"]["id"])
    assert r3.outcome == ProcessingOutcome.PROCESSED
    assert r3.payment_status == PaymentStatus.REFUNDED.value

    p_final = e2e_client.get(f"/api/v1/payments/{payment_id}", headers=_bearer(E2E_FULL_API_KEY)).json()
    assert p_final["current_status"] == PaymentStatus.REFUNDED.value
    assert p_final["version"] == 2
    assert p_final["last_event_id"] == "evt_ooo_refunded"

    events = e2e_client.get(
        f"/api/v1/payments/{payment_id}/events",
        headers=_bearer(E2E_FULL_API_KEY),
    ).json()
    assert events["pagination"]["total"] == 3
    statuses_by_evt = {item["provider_event_id"]: item["status"] for item in events["items"]}
    assert statuses_by_evt == {
        "evt_ooo_captured": WebhookEventStatus.PROCESSED.value,
        "evt_ooo_authorized_late": WebhookEventStatus.IGNORED_OUT_OF_ORDER.value,
        "evt_ooo_refunded": WebhookEventStatus.PROCESSED.value,
    }


def test_retry_after_transient_failure_succeeds_and_dead_letters_on_exhaustion(
    e2e_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    payload = {
        "provider": "razorpay",
        "event_id": "evt_retry_001",
        "event_type": "payment.captured",
        "payment_id": "pay_retry_001",
        "amount_minor": 75000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:00:00+05:30",
    }
    ingest = _post_signed_webhook(e2e_client, payload)
    assert ingest.status_code == 202
    event_id = ingest.json()["event"]["id"]

    # Attempt 1 fails transiently -> PaymentRecord creation rolls back; event enters FAILED retry queue.
    def fail_once(_event: WebhookEvent, _payment: PaymentRecord) -> None:
        raise RetryableProcessingError("downstream_timeout", "Simulated transient ledger outage.")

    fail_res = process_webhook_event(
        session_factory,
        event_id,
        on_payment_transition=fail_once,
    )
    assert fail_res.outcome == ProcessingOutcome.FAILED_RETRYABLE
    assert fail_res.event_status == WebhookEventStatus.FAILED.value
    assert fail_res.attempts == 1

    with session_factory() as session:
        assert session.query(PaymentRecord).count() == 0
        evt = session.query(WebhookEvent).filter_by(id=event_id).one()
        assert evt.next_retry_at is not None
        assert evt.last_error_code == "downstream_timeout"
        ledger = session.query(IdempotencyLedger).filter_by(webhook_event_id=event_id).one()
        assert ledger.status == IdempotencyStatus.FAILED_RETRYABLE.value

    # Gateway retry while event is awaiting retry still safely replays 202 Accepted.
    gateway_retry = _post_signed_webhook(e2e_client, payload)
    assert gateway_retry.status_code == 202
    assert gateway_retry.headers["X-Idempotency-Replayed"] == "true"

    # Due polling before next_retry_at skips event; once due, retry succeeds cleanly.
    not_due = process_pending_webhook_events(
        session_factory,
        due_before=utc_now() - timedelta(seconds=10),
    )
    assert not_due == []

    retried = process_pending_webhook_events(
        session_factory,
        due_before=utc_now() + timedelta(minutes=10),
    )
    assert len(retried) == 1
    assert retried[0].outcome == ProcessingOutcome.PROCESSED
    assert retried[0].attempts == 2
    assert retried[0].payment_status == PaymentStatus.CAPTURED.value

    # Exhausting max_attempts moves an event to DEAD_LETTER and FAILED_PERMANENT.
    bad_payload = {
        "provider": "razorpay",
        "event_id": "evt_dlq_001",
        "event_type": "payment.unknown_event",
        "payment_id": "pay_dlq_001",
        "amount_minor": 10000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:01:00+05:30",
    }
    dlq_ingest = _post_signed_webhook(e2e_client, bad_payload)
    assert dlq_ingest.status_code == 202
    dlq_id = dlq_ingest.json()["event"]["id"]

    dlq_res = process_webhook_event(session_factory, dlq_id)
    assert dlq_res.outcome == ProcessingOutcome.DEAD_LETTER
    assert dlq_res.event_status == WebhookEventStatus.DEAD_LETTER.value

    # Dead-lettered events are skipped by subsequent processor runs.
    assert process_webhook_event(session_factory, dlq_id).outcome == ProcessingOutcome.SKIPPED
    with session_factory() as session:
        dlq_ledger = session.query(IdempotencyLedger).filter_by(webhook_event_id=dlq_id).one()
        assert dlq_ledger.status == IdempotencyStatus.FAILED_PERMANENT.value


def test_concurrent_ingestion_and_concurrent_processing_prevent_duplicates(
    e2e_app: Any,
    session_factory: sessionmaker[Session],
) -> None:
    worker_count = 8
    payload = {
        "provider": "razorpay",
        "event_id": "evt_e2e_concurrent_001",
        "event_type": "payment.captured",
        "payment_id": "pay_e2e_concurrent_001",
        "amount_minor": 999900,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:15:00+05:30",
    }
    raw_bytes = json.dumps(payload).encode("utf-8")
    sig = build_webhook_signature(raw_bytes, E2E_HMAC_KEY)
    ingest_barrier = threading.Barrier(worker_count)

    def send_concurrent() -> tuple[int, str]:
        with TestClient(e2e_app) as client:
            ingest_barrier.wait(timeout=5)
            resp = client.post(
                WEBHOOK_ENDPOINT,
                content=raw_bytes,
                headers={"Content-Type": "application/json", SIGNATURE_HEADER_NAME: sig},
            )
            return resp.status_code, resp.json()["event"]["id"]

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        ingest_results = list(pool.map(lambda _: send_concurrent(), range(worker_count)))

    assert all(code == 202 for code, _ in ingest_results)
    event_ids = {eid for _, eid in ingest_results}
    assert len(event_ids) == 1
    event_id = next(iter(event_ids))

    # Now race 6 concurrent workers trying to process the same event_id.
    proc_workers = 6
    proc_barrier = threading.Barrier(proc_workers)

    def process_concurrent() -> ProcessingOutcome:
        proc_barrier.wait(timeout=5)
        return process_webhook_event(session_factory, event_id).outcome

    with ThreadPoolExecutor(max_workers=proc_workers) as pool:
        outcomes = list(pool.map(lambda _: process_concurrent(), range(proc_workers)))

    assert outcomes.count(ProcessingOutcome.PROCESSED) == 1
    assert outcomes.count(ProcessingOutcome.SKIPPED) == proc_workers - 1

    # Also test two distinct concurrent events for the SAME payment_id create ONLY 1 PaymentRecord.
    second_event = {
        **payload,
        "event_id": "evt_e2e_concurrent_002",
        "event_type": "refund.processed",
        "occurred_at": "2026-12-30T12:25:00+05:30",
    }
    with TestClient(e2e_app) as client:
        second_res = _post_signed_webhook(client, second_event)
        assert second_res.status_code == 202
        second_event_id = second_res.json()["event"]["id"]

    # Process second event -> updates single PaymentRecord instead of inserting duplicate.
    second_proc = process_webhook_event(session_factory, second_event_id)
    assert second_proc.outcome == ProcessingOutcome.PROCESSED
    assert second_proc.payment_status == PaymentStatus.REFUNDED.value

    with session_factory() as session:
        assert session.query(PaymentRecord).count() == 1
        assert session.query(WebhookEvent).count() == 2
        assert session.query(IdempotencyLedger).count() == 2


def test_concurrent_distinct_events_same_payment_create_single_payment_record(
    e2e_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    auth_payload = {
        "provider": "razorpay",
        "event_id": "evt_race_pay_auth",
        "event_type": "payment.authorized",
        "payment_id": "pay_race_single_001",
        "amount_minor": 300000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:00:00+05:30",
        "event_sequence": 1,
    }
    cap_payload = {
        "provider": "razorpay",
        "event_id": "evt_race_pay_cap",
        "event_type": "payment.captured",
        "payment_id": "pay_race_single_001",
        "amount_minor": 300000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:05:00+05:30",
        "event_sequence": 2,
    }

    r_auth = _post_signed_webhook(e2e_client, auth_payload)
    r_cap = _post_signed_webhook(e2e_client, cap_payload)
    assert r_auth.status_code == 202
    assert r_cap.status_code == 202

    event_ids = [r_auth.json()["event"]["id"], r_cap.json()["event"]["id"]]
    barrier = threading.Barrier(2)

    def run_proc(eid: str) -> ProcessingOutcome:
        barrier.wait(timeout=5)
        return process_webhook_event(session_factory, eid).outcome

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run_proc, event_ids))

    assert all(
        o in {ProcessingOutcome.PROCESSED, ProcessingOutcome.IGNORED_OUT_OF_ORDER}
        for o in outcomes
    )
    with session_factory() as session:
        payments = session.query(PaymentRecord).all()
        assert len(payments) == 1
        # Whether authorized won first or captured won first, final status cannot regress below captured
        # once captured ran (and if authorized ran second, captured stayed captured!).
        assert payments[0].current_status == PaymentStatus.CAPTURED.value


# ---------------------------------------------------------------------------
# Task 4: Security Review Verification
# ---------------------------------------------------------------------------


def test_security_headers_and_sql_injection_resistance(
    e2e_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    payload = {
        "provider": "razorpay",
        "event_id": "evt_sec_001",
        "event_type": "payment.captured",
        "payment_id": "pay_sec_001",
        "amount_minor": 45000,
        "currency": "INR",
        "occurred_at": "2026-12-30T12:00:00+05:30",
        "data": {"loan_reference": "LN-SEC-001"},
    }
    ingest = _post_signed_webhook(e2e_client, payload)
    assert ingest.status_code == 202
    assert ingest.headers["X-Content-Type-Options"] == "nosniff"
    assert ingest.headers["Cache-Control"] == "no-store"

    process_webhook_event(session_factory, ingest.json()["event"]["id"])

    # Parameterized SQLAlchemy queries treat SQL injection payloads strictly as literal strings.
    sqli_res = e2e_client.get(
        "/api/v1/payments",
        params={"loan_reference": "' OR '1'='1'; DROP TABLE payment_records; --"},
        headers=_bearer(E2E_FULL_API_KEY),
    )
    assert sqli_res.status_code == 200
    assert sqli_res.headers["X-Content-Type-Options"] == "nosniff"
    assert sqli_res.headers["Cache-Control"] == "no-store"
    assert sqli_res.json()["pagination"]["total"] == 0

    # Confirm table and data remain intact.
    verify_intact = e2e_client.get("/api/v1/payments", headers=_bearer(E2E_FULL_API_KEY))
    assert verify_intact.status_code == 200
    assert verify_intact.json()["pagination"]["total"] == 1
