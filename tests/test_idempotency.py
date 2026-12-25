"""Comprehensive Day 3 tests for idempotency ledger, replay, mismatch, atomicity, and concurrency."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.locale import utc_now
from app.core.security import (
    SIGNATURE_HEADER_NAME,
    build_webhook_signature,
    compute_payload_sha256_hex,
)
from app.db.models import (
    IdempotencyLedger,
    IdempotencyStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from app.db.repositories import DatabasePersistenceError, create_webhook_event_with_ledger
from app.main import create_app
from app.services.idempotency import build_idempotency_key

TEST_SECRET = "k9vX2mP7qL4nR8wT1yZ6bC3fH5jK0dA9-idem"
ENDPOINT = "/api/v1/webhooks/payments"


def _payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "provider": "razorpay",
        "event_id": "evt_idem_001",
        "event_type": "payment.captured",
        "payment_id": "pay_idem_001",
        "amount_minor": 250075,
        "currency": "INR",
        "occurred_at": "2026-12-25T12:15:00+05:30",
        "event_sequence": 1,
        "data": {
            "loan_reference": "LN-SHOP-777",
            "merchant_reference": "SHOP-777",
        },
    }
    data.update(overrides)
    return data


def _signed_post(client: TestClient, raw_bytes: bytes) -> Any:
    return client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: build_webhook_signature(raw_bytes, TEST_SECRET),
        },
    )


@pytest.fixture()
def idempotent_app(migrated_engine: Engine) -> Any:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=TEST_SECRET,
    )
    return create_app(settings=settings, engine=migrated_engine)


@pytest.fixture()
def client(idempotent_app: Any) -> TestClient:
    with TestClient(idempotent_app) as test_client:
        yield test_client


def _event_snapshot(event: WebhookEvent) -> tuple[Any, ...]:
    return (
        event.id,
        event.provider,
        event.provider_event_id,
        event.provider_payment_id,
        event.event_type,
        event.payload_hash,
        event.raw_payload,
        event.amount_minor,
        event.status,
        event.processing_attempts,
        event.duplicate_count,
        event.received_at,
        event.updated_at,
    )


def _ledger_snapshot(ledger: IdempotencyLedger) -> tuple[Any, ...]:
    return (
        ledger.id,
        ledger.idempotency_key,
        ledger.webhook_event_id,
        ledger.provider,
        ledger.request_hash,
        ledger.status,
        ledger.attempt_count,
        ledger.response_status_code,
        ledger.response_body,
        ledger.first_seen_at,
        ledger.last_seen_at,
        ledger.completed_at,
        ledger.updated_at,
    )


# ---------------------------------------------------------------------------
# Idempotency key derivation
# ---------------------------------------------------------------------------


def test_build_idempotency_key_normalizes_provider_and_prevents_delimiter_abuse() -> None:
    assert build_idempotency_key("  RazorPay ", " evt_123 ") == "razorpay:evt_123"
    with pytest.raises(ValueError):
        build_idempotency_key("", "evt_123")
    with pytest.raises(ValueError):
        build_idempotency_key("razorpay", "   ")
    with pytest.raises(ValueError):
        build_idempotency_key("razorpay:v1", "evt_123")


# ---------------------------------------------------------------------------
# Scenario A: First delivery
# ---------------------------------------------------------------------------


def test_first_delivery_creates_linked_event_and_ledger_with_stored_response(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    raw_bytes = json.dumps(_payload(provider="Razorpay", event_id="evt_first_001")).encode("utf-8")
    response = _signed_post(client, raw_bytes)

    assert response.status_code == 202
    assert response.headers["X-Idempotency-Replayed"] == "false"
    body = response.json()
    assert body["status"] == "accepted"
    assert body["event"]["provider"] == "razorpay"

    with session_factory() as session:
        events = session.query(WebhookEvent).all()
        ledgers = session.query(IdempotencyLedger).all()
        assert len(events) == 1
        assert len(ledgers) == 1

        event = events[0]
        ledger = ledgers[0]
        assert ledger.idempotency_key == "razorpay:evt_first_001"
        assert ledger.webhook_event_id == event.id
        assert ledger.provider == "razorpay"
        assert ledger.request_hash == compute_payload_sha256_hex(raw_bytes)
        assert ledger.request_hash == event.payload_hash
        assert ledger.status == IdempotencyStatus.COMPLETED.value
        assert ledger.attempt_count == 1
        assert ledger.response_status_code == 202
        assert ledger.response_body == response.text
        assert ledger.completed_at is not None
        assert ledger.expires_at is not None


# ---------------------------------------------------------------------------
# Scenario B: Identical duplicate delivery
# ---------------------------------------------------------------------------


def test_identical_duplicates_replay_stored_response_without_mutating_records(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    raw_bytes = json.dumps(_payload(event_id="evt_replay_001")).encode("utf-8")

    first = _signed_post(client, raw_bytes)
    assert first.status_code == 202
    assert first.headers["X-Idempotency-Replayed"] == "false"

    with session_factory() as session:
        event_before = _event_snapshot(session.query(WebhookEvent).one())
        ledger_before = _ledger_snapshot(session.query(IdempotencyLedger).one())

    second = _signed_post(client, raw_bytes)
    third = _signed_post(client, raw_bytes)

    for dup in (second, third):
        assert dup.status_code == 202
        assert dup.headers["X-Idempotency-Replayed"] == "true"
        assert dup.text == first.text
        assert dup.json() == first.json()

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1
        assert _event_snapshot(session.query(WebhookEvent).one()) == event_before
        assert _ledger_snapshot(session.query(IdempotencyLedger).one()) == ledger_before


def test_replay_returns_original_response_even_if_event_status_changes_later(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    raw_bytes = json.dumps(_payload(event_id="evt_replay_snapshot")).encode("utf-8")
    first = _signed_post(client, raw_bytes)
    assert first.status_code == 202

    # Simulate future Day 4 downstream status update on WebhookEvent.
    with session_factory() as session:
        event = session.query(WebhookEvent).one()
        event.status = WebhookEventStatus.PROCESSED.value
        session.commit()

    replay = _signed_post(client, raw_bytes)
    assert replay.status_code == 202
    assert replay.headers["X-Idempotency-Replayed"] == "true"
    assert replay.json() == first.json()
    assert replay.json()["event"]["status"] == WebhookEventStatus.RECEIVED.value


# ---------------------------------------------------------------------------
# Scenario C: Payload mismatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutated_bytes",
    [
        json.dumps(_payload(event_id="evt_mismatch_001", amount_minor=999999)).encode("utf-8"),
        # Identical semantic JSON with 1 extra trailing space changes raw SHA-256 hash.
        json.dumps(_payload(event_id="evt_mismatch_001")).encode("utf-8") + b" ",
    ],
)
def test_payload_mismatch_returns_409_and_preserves_original_records(
    client: TestClient,
    session_factory: sessionmaker[Session],
    mutated_bytes: bytes,
) -> None:
    original_bytes = json.dumps(_payload(event_id="evt_mismatch_001")).encode("utf-8")
    first = _signed_post(client, original_bytes)
    assert first.status_code == 202

    with session_factory() as session:
        event_before = _event_snapshot(session.query(WebhookEvent).one())
        ledger_before = _ledger_snapshot(session.query(IdempotencyLedger).one())

    conflict = _signed_post(client, mutated_bytes)
    assert conflict.status_code == 409
    body = conflict.json()
    assert body["error"]["code"] == "idempotency_payload_mismatch"
    assert "LN-SHOP-777" not in conflict.text
    assert "999999" not in conflict.text

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1
        assert _event_snapshot(session.query(WebhookEvent).one()) == event_before
        assert _ledger_snapshot(session.query(IdempotencyLedger).one()) == ledger_before


# ---------------------------------------------------------------------------
# Provider identity isolation
# ---------------------------------------------------------------------------


def test_same_event_id_across_different_providers_creates_distinct_records(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    rzp_bytes = json.dumps(_payload(provider="razorpay", event_id="evt_shared_001")).encode("utf-8")
    cf_bytes = json.dumps(_payload(provider="cashfree", event_id="evt_shared_001")).encode("utf-8")

    res_rzp = _signed_post(client, rzp_bytes)
    res_cf = _signed_post(client, cf_bytes)

    assert res_rzp.status_code == 202
    assert res_cf.status_code == 202
    assert res_rzp.json()["event"]["id"] != res_cf.json()["event"]["id"]

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 2
        keys = {row.idempotency_key for row in session.query(IdempotencyLedger).all()}
        assert keys == {"razorpay:evt_shared_001", "cashfree:evt_shared_001"}


def test_provider_case_normalization_resolves_to_same_idempotency_record(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    upper_bytes = json.dumps(_payload(provider="RAZORPAY", event_id="evt_case_001")).encode("utf-8")
    lower_bytes = json.dumps(_payload(provider="razorpay", event_id="evt_case_001")).encode("utf-8")

    first = _signed_post(client, upper_bytes)
    assert first.status_code == 202

    # Different raw bytes ("RAZORPAY" vs "razorpay") for the SAME normalized identity trigger 409 mismatch.
    conflict = _signed_post(client, lower_bytes)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_payload_mismatch"

    # Identical bytes with uppercase provider replay cleanly.
    replay = _signed_post(client, upper_bytes)
    assert replay.status_code == 202
    assert replay.headers["X-Idempotency-Replayed"] == "true"

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1


# ---------------------------------------------------------------------------
# Transaction atomicity & no-orphan safety
# ---------------------------------------------------------------------------


def test_failed_ledger_insert_rolls_back_webhook_event_atomically(
    session_factory: sessionmaker[Session],
) -> None:
    now = utc_now()
    valid_event = WebhookEvent(
        id=str(uuid.uuid4()),
        provider="razorpay",
        provider_event_id="evt_atomic_001",
        provider_payment_id="pay_atomic_001",
        event_type="payment.captured",
        payload_hash="a" * 64,
        raw_payload='{"event_id":"evt_atomic_001"}',
        signature_verified=True,
        amount_minor=10000,
        currency="INR",
        status=WebhookEventStatus.RECEIVED.value,
        provider_event_at=datetime(2026, 12, 25, 6, 0, 0, tzinfo=timezone.utc),
        received_at=now,
    )
    # Invalid status violates ck_idempotency_ledger_status_valid AFTER WebhookEvent flushes!
    bad_ledger = IdempotencyLedger(
        id=str(uuid.uuid4()),
        idempotency_key="razorpay:evt_atomic_001",
        webhook_event_id=valid_event.id,
        provider="razorpay",
        request_hash="a" * 64,
        status="invalid_status_forces_rollback",
        attempt_count=1,
        first_seen_at=now,
        last_seen_at=now,
    )

    with pytest.raises(DatabasePersistenceError):
        create_webhook_event_with_ledger(
            session_factory,
            event_record=valid_event,
            ledger_record=bad_ledger,
        )

    # Zero orphaned rows remain in either table.
    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 0
        assert session.query(IdempotencyLedger).count() == 0


def test_in_progress_ledger_conflict_handling(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    raw_bytes = json.dumps(_payload(event_id="evt_inflight_001")).encode("utf-8")
    payload_hash = compute_payload_sha256_hex(raw_bytes)
    now = utc_now()
    event_id = str(uuid.uuid4())

    with session_factory() as session:
        session.add(
            WebhookEvent(
                id=event_id,
                provider="razorpay",
                provider_event_id="evt_inflight_001",
                provider_payment_id="pay_idem_001",
                event_type="payment.captured",
                payload_hash=payload_hash,
                raw_payload=raw_bytes.decode("utf-8"),
                signature_verified=True,
                amount_minor=250075,
                currency="INR",
                status=WebhookEventStatus.PROCESSING.value,
                provider_event_at=now,
                received_at=now,
            )
        )
        session.flush()
        session.add(
            IdempotencyLedger(
                id=str(uuid.uuid4()),
                idempotency_key="razorpay:evt_inflight_001",
                webhook_event_id=event_id,
                provider="razorpay",
                request_hash=payload_hash,
                status=IdempotencyStatus.IN_PROGRESS.value,
                attempt_count=1,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        session.commit()

    in_flight_res = _signed_post(client, raw_bytes)
    assert in_flight_res.status_code == 409
    assert in_flight_res.json()["error"]["code"] == "idempotency_in_progress"

    different_bytes = json.dumps(_payload(event_id="evt_inflight_001", amount_minor=100)).encode("utf-8")
    mismatch_res = _signed_post(client, different_bytes)
    assert mismatch_res.status_code == 409
    assert mismatch_res.json()["error"]["code"] == "idempotency_payload_mismatch"


# ---------------------------------------------------------------------------
# Scenario D: Real concurrent duplicate requests
# ---------------------------------------------------------------------------


def test_concurrent_identical_requests_create_exactly_one_event_and_replay_all(
    idempotent_app: Any,
    session_factory: sessionmaker[Session],
) -> None:
    worker_count = 10
    raw_bytes = json.dumps(_payload(event_id="evt_concurrent_001")).encode("utf-8")
    signature = build_webhook_signature(raw_bytes, TEST_SECRET)
    headers = {"Content-Type": "application/json", SIGNATURE_HEADER_NAME: signature}
    barrier = threading.Barrier(worker_count)

    def send_one() -> tuple[int, str, str]:
        with TestClient(idempotent_app) as thread_client:
            barrier.wait(timeout=5)
            resp = thread_client.post(ENDPOINT, content=raw_bytes, headers=headers)
            return resp.status_code, resp.text, resp.headers.get("X-Idempotency-Replayed", "")

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(pool.map(lambda _: send_one(), range(worker_count)))

    status_codes = [r[0] for r in results]
    bodies = {r[1] for r in results}
    replay_flags = [r[2] for r in results]

    assert status_codes == [202] * worker_count
    assert len(bodies) == 1
    assert replay_flags.count("false") == 1
    assert replay_flags.count("true") == worker_count - 1

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1


def test_concurrent_mixed_same_and_different_payload_race_is_safe(
    idempotent_app: Any,
    session_factory: sessionmaker[Session],
) -> None:
    bytes_a = json.dumps(_payload(event_id="evt_race_mixed", amount_minor=10000)).encode("utf-8")
    bytes_b = json.dumps(_payload(event_id="evt_race_mixed", amount_minor=99900)).encode("utf-8")
    sig_a = build_webhook_signature(bytes_a, TEST_SECRET)
    sig_b = build_webhook_signature(bytes_b, TEST_SECRET)

    inputs = [(bytes_a, sig_a)] * 4 + [(bytes_b, sig_b)] * 4
    barrier = threading.Barrier(len(inputs))

    def send_payload(item: tuple[bytes, str]) -> tuple[int, dict[str, Any]]:
        payload_bytes, sig = item
        with TestClient(idempotent_app) as thread_client:
            barrier.wait(timeout=5)
            resp = thread_client.post(
                ENDPOINT,
                content=payload_bytes,
                headers={"Content-Type": "application/json", SIGNATURE_HEADER_NAME: sig},
            )
            return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
        results = list(pool.map(send_payload, inputs))

    accepted = [r for r in results if r[0] == 202]
    conflicts = [r for r in results if r[0] == 409]
    assert len(accepted) == 4
    assert len(conflicts) == 4
    assert len({json.dumps(r[1], sort_keys=True) for r in accepted}) == 1
    assert all(r[1]["error"]["code"] == "idempotency_payload_mismatch" for r in conflicts)

    with session_factory() as session:
        assert session.query(WebhookEvent).count() == 1
        assert session.query(IdempotencyLedger).count() == 1
