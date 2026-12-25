"""Integration tests for POST /api/v1/webhooks/payments and OpenAPI docs."""

from __future__ import annotations

import json
from datetime import timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.security import SIGNATURE_HEADER_NAME, build_webhook_signature, compute_payload_sha256_hex
from app.db.models import WebhookEvent, WebhookEventStatus
from app.main import create_app

TEST_WEBHOOK_SECRET = "test-hmac-key-7xL9pQ2mR4nV8wY1zC6bF3hJ5kN0dA9"
ENDPOINT = "/api/v1/webhooks/payments"


def _sample_payload_dict(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "provider": "razorpay",
        "event_id": "evt_day2_001",
        "event_type": "payment.captured",
        "payment_id": "pay_day2_001",
        "amount_minor": 125050,
        "currency": "INR",
        "occurred_at": "2026-12-24T13:50:00+05:30",
        "event_sequence": 2,
        "data": {
            "loan_reference": "LN-SHOP-101",
            "merchant_reference": "SHOP-101",
            "method": "upi",
        },
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def api_client(migrated_engine: Engine) -> TestClient:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=TEST_WEBHOOK_SECRET,
        WEBHOOK_MAX_BODY_BYTES=4096,
    )
    app = create_app(settings=settings, engine=migrated_engine)
    with TestClient(app) as client:
        yield client


def _count_webhook_events(session_factory: sessionmaker[Any]) -> int:
    with session_factory() as session:
        return session.query(WebhookEvent).count()


def test_valid_signed_webhook_persists_exact_raw_payload_and_returns_ist(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    # Intentionally format with custom spacing & unsorted keys to prove exact raw bytes are signed & saved.
    raw_bytes = (
        b'{\n  "event_type": "payment.captured",\n'
        b'  "provider": "Razorpay",\n'
        b'  "event_id": "evt_raw_001",\n'
        b'  "payment_id": "pay_raw_001",\n'
        b'  "amount_minor": 125050,\n'
        b'  "currency": "INR",\n'
        b'  "occurred_at": "2026-12-24T13:50:00+05:30",\n'
        b'  "data": {"loan_reference": "LN-SHOP-101"}\n}'
    )
    signature = build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET)

    response = api_client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: signature,
        },
    )

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert body["event"]["provider"] == "razorpay"
    assert body["event"]["provider_event_id"] == "evt_raw_001"
    assert body["event"]["provider_payment_id"] == "pay_raw_001"
    assert body["event"]["amount_minor"] == 125050
    assert body["event"]["amount_formatted"] == "₹1,250.50"
    assert body["event"]["status"] == WebhookEventStatus.RECEIVED.value
    assert body["event"]["signature_verified"] is True
    assert body["event"]["received_at_ist"].endswith(" IST")

    with session_factory() as session:
        saved = session.query(WebhookEvent).one()
        assert saved.provider == "razorpay"
        assert saved.provider_event_id == "evt_raw_001"
        assert saved.provider_payment_id == "pay_raw_001"
        assert saved.raw_payload == raw_bytes.decode("utf-8")
        assert saved.payload_hash == compute_payload_sha256_hex(raw_bytes)
        assert saved.signature_verified is True
        assert saved.signature_header is not None
        assert signature not in saved.signature_header
        assert saved.status == WebhookEventStatus.RECEIVED.value
        assert saved.processing_attempts == 0
        assert saved.payment_record_id is None
        assert saved.provider_event_at.tzinfo == timezone.utc
        assert saved.provider_event_at.hour == 8
        assert saved.provider_event_at.minute == 20


def test_invalid_signature_rejected_and_creates_no_db_record(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    raw_bytes = json.dumps(_sample_payload_dict()).encode("utf-8")
    response = api_client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: "sha256=" + ("0" * 64),
        },
    )

    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": "invalid_signature",
            "message": "Webhook signature verification failed.",
            "details": None,
        }
    }
    assert _count_webhook_events(session_factory) == 0


def test_missing_signature_rejected_and_creates_no_db_record(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    raw_bytes = json.dumps(_sample_payload_dict()).encode("utf-8")
    response = api_client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_signature"
    assert _count_webhook_events(session_factory) == 0


def test_invalid_signature_takes_precedence_over_malformed_json(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    # Proves signature verification occurs before JSON parsing.
    response = api_client.post(
        ENDPOINT,
        content=b"{not-valid-json",
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: "sha256=badformat",
        },
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "malformed_signature"
    assert _count_webhook_events(session_factory) == 0


@pytest.mark.parametrize(
    "bad_body",
    [
        b"",
        b"   ",
        b"{invalid-json",
        b"\xff\xfe\xfd",
    ],
)
def test_malformed_json_with_valid_signature_rejected(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
    bad_body: bytes,
) -> None:
    signature = build_webhook_signature(bad_body, TEST_WEBHOOK_SECRET)
    response = api_client.post(
        ENDPOINT,
        content=bad_body,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: signature,
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_json"
    assert _count_webhook_events(session_factory) == 0


def test_unsupported_content_type_rejected(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    raw_bytes = json.dumps(_sample_payload_dict()).encode("utf-8")
    signature = build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET)

    response = api_client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "text/plain",
            SIGNATURE_HEADER_NAME: signature,
        },
    )

    assert response.status_code == 415
    assert response.json()["error"]["code"] == "unsupported_content_type"
    assert _count_webhook_events(session_factory) == 0


def test_oversized_payload_rejected(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    oversized = b'{"padding":"' + (b"x" * 5000) + b'"}'
    signature = build_webhook_signature(oversized, TEST_WEBHOOK_SECRET)

    response = api_client.post(
        ENDPOINT,
        content=oversized,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: signature,
        },
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert _count_webhook_events(session_factory) == 0


@pytest.mark.parametrize(
    "bad_payload",
    [
        [],
        "just-a-string",
        {k: v for k, v in _sample_payload_dict().items() if k != "event_id"},
        {k: v for k, v in _sample_payload_dict().items() if k != "event_type"},
        {k: v for k, v in _sample_payload_dict().items() if k != "payment_id"},
        _sample_payload_dict(amount_minor=125.50),
        _sample_payload_dict(amount_minor=True),
        _sample_payload_dict(amount_minor=-10),
        _sample_payload_dict(currency="inr"),
        _sample_payload_dict(occurred_at="2026-12-24T13:50:00"),
        _sample_payload_dict(unexpected_top_level_field="oops"),
    ],
)
def test_invalid_payload_structure_or_fields_rejected(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
    bad_payload: object,
) -> None:
    raw_bytes = json.dumps(bad_payload).encode("utf-8")
    signature = build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET)

    response = api_client.post(
        ENDPOINT,
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: signature,
        },
    )

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert _count_webhook_events(session_factory) == 0


def test_duplicate_provider_event_replays_original_response(
    api_client: TestClient,
    session_factory: sessionmaker[Any],
) -> None:
    raw_bytes = json.dumps(_sample_payload_dict(event_id="evt_dup_day3")).encode("utf-8")
    signature = build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET)
    headers = {"Content-Type": "application/json", SIGNATURE_HEADER_NAME: signature}

    first = api_client.post(ENDPOINT, content=raw_bytes, headers=headers)
    assert first.status_code == 202
    assert first.headers["X-Idempotency-Replayed"] == "false"

    second = api_client.post(ENDPOINT, content=raw_bytes, headers=headers)
    assert second.status_code == 202
    assert second.headers["X-Idempotency-Replayed"] == "true"
    assert second.json() == first.json()
    assert _count_webhook_events(session_factory) == 1


def test_unconfigured_signing_secret_fails_closed(migrated_engine: Engine) -> None:
    settings = Settings(
        _env_file=None,
        APP_ENV="development",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=None,
    )
    app = create_app(settings=settings, engine=migrated_engine)
    raw_bytes = json.dumps(_sample_payload_dict()).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        SIGNATURE_HEADER_NAME: build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET),
    }

    with TestClient(app) as client:
        response = client.post(ENDPOINT, content=raw_bytes, headers=headers)

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "webhook_configuration_error"


def test_database_failure_returns_safe_error_without_leaking_internals(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=TEST_WEBHOOK_SECRET,
    )
    app = create_app(settings=settings, engine=migrated_engine)

    def broken_session_factory() -> Any:
        raise RuntimeError("unused")

    from sqlalchemy.exc import OperationalError

    def failing_commit(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError(
            "INSERT INTO webhook_events ...",
            {},
            Exception("FATAL: password authentication failed for user secret_db_user"),
        )

    monkeypatch.setattr("app.db.repositories.session_scope", failing_commit)

    raw_bytes = json.dumps(_sample_payload_dict()).encode("utf-8")
    signature = build_webhook_signature(raw_bytes, TEST_WEBHOOK_SECRET)

    with TestClient(app) as client:
        response = client.post(
            ENDPOINT,
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER_NAME: signature,
            },
        )

    assert response.status_code == 503
    body = response.json()
    assert body == {
        "error": {
            "code": "database_persistence_error",
            "message": "Unable to persist webhook event.",
            "details": None,
        }
    }
    assert "secret_db_user" not in response.text
    assert "OperationalError" not in response.text
    assert "INSERT INTO" not in response.text
    del broken_session_factory


def test_openapi_and_swagger_docs_expose_webhook_contract(api_client: TestClient) -> None:
    docs_response = api_client.get("/docs")
    assert docs_response.status_code == 200
    assert "Swagger UI" in docs_response.text or "swagger-ui" in docs_response.text.lower()

    openapi_response = api_client.get("/openapi.json")
    assert openapi_response.status_code == 200
    schema = openapi_response.json()

    path_item = schema["paths"][ENDPOINT]["post"]
    param_names = {param["name"] for param in path_item.get("parameters", [])}
    assert SIGNATURE_HEADER_NAME in param_names
    assert "PaymentWebhookPayload" in schema["components"]["schemas"]
    assert "ErrorResponse" in schema["components"]["schemas"]
    for code in ("202", "400", "401", "409", "413", "415", "422", "500", "503"):
        assert code in path_item["responses"]


def test_production_app_disables_swagger_docs(migrated_engine: Engine) -> None:
    settings = Settings(
        _env_file=None,
        APP_ENV="production",
        DEBUG=False,
        DATABASE_URL="postgresql+psycopg://app_user:UltraStr0ng!Pass@db.internal:5432/webhooks",
        WEBHOOK_SIGNING_SECRET=TEST_WEBHOOK_SECRET,
    )
    app = create_app(settings=settings, engine=migrated_engine)
    with TestClient(app) as client:
        docs_res = client.get("/docs")
        openapi_res = client.get("/openapi.json")

    assert docs_res.status_code == 404
    assert docs_res.json()["error"]["code"] == "http_error"
    assert openapi_res.status_code == 404
