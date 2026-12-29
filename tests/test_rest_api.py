"""Comprehensive Day 4 tests for REST endpoints, Bearer auth, RBAC, pagination, filtering, and errors."""

from __future__ import annotations

import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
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

WEBHOOK_KEY = "k9vX2mP7qL4nR8wT1yZ6bC3fH5jK0dA9-hmac"
FULL_API_KEY = "full-ops-read-token-9mP2qL7wR4nV8yZ1cF6h"
WEBHOOK_ONLY_KEY = "audit-webhooks-only-3xK5nQ8wR2tV7yB1zM4j"


@pytest.fixture()
def rest_app(migrated_engine: Engine) -> Any:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=WEBHOOK_KEY,
        API_ACCESS_KEY=FULL_API_KEY,
        API_WEBHOOK_READONLY_KEY=WEBHOOK_ONLY_KEY,
    )
    return create_app(settings=settings, engine=migrated_engine)


@pytest.fixture()
def rest_client(rest_app: Any) -> TestClient:
    with TestClient(rest_app) as client:
        yield client


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_sample_data(session_factory: sessionmaker[Session]) -> dict[str, str]:
    base_time = datetime(2026, 12, 29, 6, 0, 0, tzinfo=timezone.utc)
    p1_id = str(uuid.uuid4())
    p2_id = str(uuid.uuid4())
    p3_id = str(uuid.uuid4())
    e1_id = str(uuid.uuid4())
    e2_id = str(uuid.uuid4())
    e3_id = str(uuid.uuid4())

    with session_factory() as session:
        p1 = PaymentRecord(
            id=p1_id,
            provider="razorpay",
            provider_payment_id="pay_rest_001",
            loan_reference="LN-SHOP-001",
            merchant_reference="SHOP-001",
            amount_minor=123456789,
            currency="INR",
            current_status=PaymentStatus.CAPTURED.value,
            last_event_id="evt_rest_001",
            last_event_type="payment.captured",
            last_event_occurred_at=base_time + timedelta(minutes=1),
            last_event_sequence=2,
            version=2,
            created_at=base_time,
            updated_at=base_time + timedelta(minutes=1),
        )
        p2 = PaymentRecord(
            id=p2_id,
            provider="cashfree",
            provider_payment_id="pay_rest_002",
            loan_reference="LN-SHOP-002",
            merchant_reference="SHOP-002",
            amount_minor=500000,
            currency="INR",
            current_status=PaymentStatus.AUTHORIZED.value,
            last_event_id="evt_rest_002",
            last_event_type="payment.authorized",
            last_event_occurred_at=base_time + timedelta(minutes=5),
            last_event_sequence=1,
            version=1,
            created_at=base_time + timedelta(minutes=5),
            updated_at=base_time + timedelta(minutes=5),
        )
        p3 = PaymentRecord(
            id=p3_id,
            provider="razorpay",
            provider_payment_id="pay_rest_003",
            loan_reference="LN-SHOP-001",
            merchant_reference="SHOP-003",
            amount_minor=25000,
            currency="INR",
            current_status=PaymentStatus.FAILED.value,
            last_event_id="evt_rest_003",
            last_event_type="payment.failed",
            last_event_occurred_at=base_time + timedelta(minutes=10),
            last_event_sequence=1,
            version=1,
            created_at=base_time + timedelta(minutes=10),
            updated_at=base_time + timedelta(minutes=10),
        )
        session.add_all([p1, p2, p3])
        session.flush()

        e1 = WebhookEvent(
            id=e1_id,
            provider="razorpay",
            provider_event_id="evt_rest_001",
            provider_payment_id="pay_rest_001",
            payment_record_id=p1_id,
            event_type="payment.captured",
            payload_hash="a" * 64,
            raw_payload='{"event_id":"evt_rest_001","secret_note":"do-not-expose"}',
            signature_header="sha256=12345678...abcd",
            signature_verified=True,
            amount_minor=123456789,
            currency="INR",
            status=WebhookEventStatus.PROCESSED.value,
            processing_attempts=1,
            provider_event_at=base_time + timedelta(minutes=1),
            provider_event_sequence=2,
            received_at=base_time + timedelta(minutes=1, seconds=2),
            processed_at=base_time + timedelta(minutes=1, seconds=3),
            created_at=base_time + timedelta(minutes=1, seconds=2),
            updated_at=base_time + timedelta(minutes=1, seconds=3),
        )
        e2 = WebhookEvent(
            id=e2_id,
            provider="cashfree",
            provider_event_id="evt_rest_002",
            provider_payment_id="pay_rest_002",
            payment_record_id=p2_id,
            event_type="payment.authorized",
            payload_hash="b" * 64,
            raw_payload='{"event_id":"evt_rest_002"}',
            signature_header="sha256=22345678...abce",
            signature_verified=True,
            amount_minor=500000,
            currency="INR",
            status=WebhookEventStatus.RECEIVED.value,
            processing_attempts=0,
            provider_event_at=base_time + timedelta(minutes=5),
            provider_event_sequence=1,
            received_at=base_time + timedelta(minutes=5, seconds=2),
            created_at=base_time + timedelta(minutes=5, seconds=2),
            updated_at=base_time + timedelta(minutes=5, seconds=2),
        )
        e3 = WebhookEvent(
            id=e3_id,
            provider="razorpay",
            provider_event_id="evt_rest_003",
            provider_payment_id="pay_rest_001",
            payment_record_id=p1_id,
            event_type="payment.authorized",
            payload_hash="c" * 64,
            raw_payload='{"event_id":"evt_rest_003"}',
            signature_header="sha256=32345678...abcf",
            signature_verified=True,
            amount_minor=123456789,
            currency="INR",
            status=WebhookEventStatus.IGNORED_OUT_OF_ORDER.value,
            processing_attempts=1,
            provider_event_at=base_time,
            provider_event_sequence=1,
            received_at=base_time + timedelta(minutes=10),
            created_at=base_time + timedelta(minutes=10),
            updated_at=base_time + timedelta(minutes=10),
        )
        session.add_all([e1, e2, e3])
        session.flush()

        session.add(
            IdempotencyLedger(
                id=str(uuid.uuid4()),
                idempotency_key="razorpay:evt_rest_001",
                webhook_event_id=e1_id,
                provider="razorpay",
                request_hash="a" * 64,
                status=IdempotencyStatus.COMPLETED.value,
                attempt_count=1,
                response_status_code=202,
                response_body='{"status":"accepted"}',
                first_seen_at=base_time + timedelta(minutes=1, seconds=2),
                last_seen_at=base_time + timedelta(minutes=1, seconds=2),
                completed_at=base_time + timedelta(minutes=1, seconds=2),
                created_at=base_time + timedelta(minutes=1, seconds=2),
                updated_at=base_time + timedelta(minutes=1, seconds=2),
            )
        )
        session.commit()

    return {
        "p1": p1_id,
        "p2": p2_id,
        "p3": p3_id,
        "e1": e1_id,
        "e2": e2_id,
        "e3": e3_id,
    }


# ---------------------------------------------------------------------------
# Health & OpenAPI documentation
# ---------------------------------------------------------------------------


def test_health_endpoint_is_public_and_india_localized(rest_client: TestClient) -> None:
    res = rest_client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["currency"] == "INR"
    assert body["timezone"] == "Asia/Kolkata"
    assert body["timestamp_ist"].endswith(" IST")


def test_openapi_documents_rest_endpoints_and_bearer_auth(rest_client: TestClient) -> None:
    schema_res = rest_client.get("/openapi.json")
    assert schema_res.status_code == 200
    schema = schema_res.json()

    assert "BearerApiKey" in schema["components"]["securitySchemes"]
    for path in (
        "/api/v1/payments",
        "/api/v1/payments/{payment_id}",
        "/api/v1/payments/{payment_id}/events",
        "/api/v1/webhooks/events",
        "/api/v1/webhooks/events/{event_id}",
        "/api/v1/webhooks/payments",
        "/health",
    ):
        assert path in schema["paths"]

    payments_get = schema["paths"]["/api/v1/payments"]["get"]
    for status_code in ("200", "401", "403", "422", "500", "503"):
        assert status_code in payments_get["responses"]

    docs_res = rest_client.get("/docs")
    assert docs_res.status_code == 200


# ---------------------------------------------------------------------------
# Authentication (401) & Authorization (403)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/payments",
        f"/api/v1/payments/{uuid.uuid4()}",
        f"/api/v1/payments/{uuid.uuid4()}/events",
        "/api/v1/webhooks/events",
        f"/api/v1/webhooks/events/{uuid.uuid4()}",
    ],
)
def test_missing_or_invalid_credentials_return_401(
    rest_client: TestClient,
    path: str,
) -> None:
    no_auth = rest_client.get(path)
    assert no_auth.status_code == 401
    assert no_auth.headers["www-authenticate"] == "Bearer"
    assert no_auth.json()["error"]["code"] == "missing_credentials"

    wrong_scheme = rest_client.get(path, headers={"Authorization": "Basic dXNlcjpwYXNz"})
    assert wrong_scheme.status_code == 401
    assert wrong_scheme.headers["www-authenticate"] == "Bearer"
    assert wrong_scheme.json()["error"]["code"] == "invalid_authentication_scheme"

    bad_key = rest_client.get(path, headers=_bearer("wrong-api-key-123456"))
    assert bad_key.status_code == 401
    assert bad_key.headers["www-authenticate"] == "Bearer"
    assert bad_key.json()["error"]["code"] == "invalid_credentials"


def test_empty_bearer_token_returns_401(rest_client: TestClient) -> None:
    res = rest_client.get("/api/v1/payments", headers={"Authorization": "Bearer   "})
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "invalid_authentication_scheme"


def test_constant_time_compare_and_no_secret_logging(
    rest_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    calls: list[tuple[bytes | str, bytes | str]] = []
    real_compare = hmac.compare_digest

    def spy_compare(a: bytes | str, b: bytes | str) -> bool:
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy_compare)
    # Use full key (1st configured key) — still compares both configured keys without short-circuiting.
    res = rest_client.get("/api/v1/payments", headers=_bearer(FULL_API_KEY))
    assert res.status_code == 200
    assert len(calls) == 2

    bad_attempt = "super-secret-caller-token-attempt"
    fail_res = rest_client.get("/api/v1/payments", headers=_bearer(bad_attempt))
    assert fail_res.status_code == 401
    assert FULL_API_KEY not in caplog.text
    assert WEBHOOK_ONLY_KEY not in caplog.text
    assert bad_attempt not in caplog.text


def test_readonly_webhook_key_gets_403_on_payments_and_200_on_events(
    rest_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    ids = _seed_sample_data(session_factory)

    # Allowed on webhook events endpoints
    events_res = rest_client.get("/api/v1/webhooks/events", headers=_bearer(WEBHOOK_ONLY_KEY))
    assert events_res.status_code == 200
    event_detail = rest_client.get(
        f"/api/v1/webhooks/events/{ids['e1']}", headers=_bearer(WEBHOOK_ONLY_KEY)
    )
    assert event_detail.status_code == 200

    # Forbidden (403) on payment endpoints
    for path in (
        "/api/v1/payments",
        f"/api/v1/payments/{ids['p1']}",
        f"/api/v1/payments/{ids['p1']}/events",
    ):
        denied = rest_client.get(path, headers=_bearer(WEBHOOK_ONLY_KEY))
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "insufficient_permissions"
        assert "payments:read" in denied.json()["error"]["message"]


def test_unconfigured_api_keys_fail_closed(migrated_engine: Engine) -> None:
    settings = Settings(
        _env_file=None,
        APP_ENV="development",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=WEBHOOK_KEY,
        API_ACCESS_KEY=None,
        API_WEBHOOK_READONLY_KEY=None,
    )
    app = create_app(settings=settings, engine=migrated_engine)
    with TestClient(app) as client:
        res = client.get("/api/v1/payments", headers=_bearer(FULL_API_KEY))
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "api_auth_configuration_error"


# ---------------------------------------------------------------------------
# Successful retrieval, formatting, pagination, and filtering
# ---------------------------------------------------------------------------


def test_payments_list_get_and_subresource_events_with_india_formatting(
    rest_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    ids = _seed_sample_data(session_factory)

    list_res = rest_client.get("/api/v1/payments", headers=_bearer(FULL_API_KEY))
    assert list_res.status_code == 200
    payload = list_res.json()
    assert payload["pagination"] == {
        "total": 3,
        "limit": 20,
        "offset": 0,
        "count": 3,
        "has_next": False,
        "has_previous": False,
    }
    # Default sort is desc by created_at (p3, p2, p1)
    assert [item["id"] for item in payload["items"]] == [ids["p3"], ids["p2"], ids["p1"]]

    # Single payment lookup & Indian lakh/crore + IST verification
    detail_res = rest_client.get(f"/api/v1/payments/{ids['p1']}", headers=_bearer(FULL_API_KEY))
    assert detail_res.status_code == 200
    p1_data = detail_res.json()
    assert p1_data["amount_minor"] == 123456789
    assert p1_data["currency"] == "INR"
    assert p1_data["amount_formatted"] == "₹12,34,567.89"
    assert p1_data["created_at_ist"] == "29/12/2026 11:30:00 IST"
    assert p1_data["last_event_occurred_at_ist"] == "29/12/2026 11:31:00 IST"

    # Payment's linked webhook events sub-resource
    sub_res = rest_client.get(
        f"/api/v1/payments/{ids['p1']}/events?sort_order=asc",
        headers=_bearer(FULL_API_KEY),
    )
    assert sub_res.status_code == 200
    sub_data = sub_res.json()
    assert sub_data["pagination"]["total"] == 2
    assert [item["id"] for item in sub_data["items"]] == [ids["e1"], ids["e3"]]


def test_webhook_events_list_and_detail_include_idempotency_and_hide_raw_payload(
    rest_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    ids = _seed_sample_data(session_factory)

    res = rest_client.get(f"/api/v1/webhooks/events/{ids['e1']}", headers=_bearer(FULL_API_KEY))
    assert res.status_code == 200
    body = res.json()
    assert body["provider_event_id"] == "evt_rest_001"
    assert body["amount_formatted"] == "₹12,34,567.89"
    assert body["received_at_ist"].endswith(" IST")
    assert body["idempotency"]["idempotency_key"] == "razorpay:evt_rest_001"
    assert body["idempotency"]["status"] == "completed"
    assert body["idempotency"]["response_status_code"] == 202
    assert "raw_payload" not in body
    assert "do-not-expose" not in res.text


def test_end_to_end_ingested_webhook_visible_via_rest_events_endpoint(
    rest_client: TestClient,
) -> None:
    raw_bytes = json.dumps(
        {
            "provider": "razorpay",
            "event_id": "evt_e2e_day4",
            "event_type": "payment.captured",
            "payment_id": "pay_e2e_day4",
            "amount_minor": 1000000,
            "currency": "INR",
            "occurred_at": "2026-12-29T12:00:00+05:30",
        }
    ).encode("utf-8")
    ingest_res = rest_client.post(
        "/api/v1/webhooks/payments",
        content=raw_bytes,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER_NAME: build_webhook_signature(raw_bytes, WEBHOOK_KEY),
        },
    )
    assert ingest_res.status_code == 202
    created_id = ingest_res.json()["event"]["id"]

    fetch_res = rest_client.get(f"/api/v1/webhooks/events/{created_id}", headers=_bearer(FULL_API_KEY))
    assert fetch_res.status_code == 200
    fetched = fetch_res.json()
    assert fetched["id"] == created_id
    assert fetched["amount_formatted"] == "₹10,000.00"
    assert fetched["idempotency"]["idempotency_key"] == "razorpay:evt_e2e_day4"


def test_pagination_boundaries_across_pages(
    rest_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    ids = _seed_sample_data(session_factory)

    page1 = rest_client.get(
        "/api/v1/payments?limit=2&offset=0&sort_order=asc",
        headers=_bearer(FULL_API_KEY),
    ).json()
    assert [i["id"] for i in page1["items"]] == [ids["p1"], ids["p2"]]
    assert page1["pagination"] == {
        "total": 3,
        "limit": 2,
        "offset": 0,
        "count": 2,
        "has_next": True,
        "has_previous": False,
    }

    page2 = rest_client.get(
        "/api/v1/payments?limit=2&offset=2&sort_order=asc",
        headers=_bearer(FULL_API_KEY),
    ).json()
    assert [i["id"] for i in page2["items"]] == [ids["p3"]]
    assert page2["pagination"] == {
        "total": 3,
        "limit": 2,
        "offset": 2,
        "count": 1,
        "has_next": False,
        "has_previous": True,
    }

    past_end = rest_client.get(
        "/api/v1/payments?limit=2&offset=10",
        headers=_bearer(FULL_API_KEY),
    ).json()
    assert past_end["items"] == []
    assert past_end["pagination"] == {
        "total": 3,
        "limit": 2,
        "offset": 10,
        "count": 0,
        "has_next": False,
        "has_previous": True,
    }


def test_payment_and_event_filters(
    rest_client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    ids = _seed_sample_data(session_factory)

    # Case-normalized provider + loan_reference + status
    res_p = rest_client.get(
        "/api/v1/payments?provider=RazorPay&loan_reference=LN-SHOP-001&status=captured",
        headers=_bearer(FULL_API_KEY),
    )
    assert res_p.status_code == 200
    assert [i["id"] for i in res_p.json()["items"]] == [ids["p1"]]

    # IST date range query on payments (11:32 IST to 11:38 IST -> only p2 created at 11:35 IST)
    res_range = rest_client.get(
        "/api/v1/payments",
        params={
            "created_from": "2026-12-29T11:32:00+05:30",
            "created_to": "2026-12-29T11:38:00+05:30",
        },
        headers=_bearer(FULL_API_KEY),
    )
    assert res_range.status_code == 200
    assert [i["id"] for i in res_range.json()["items"]] == [ids["p2"]]

    # Webhook events filtered by status + event_type + payment_record_id
    res_e = rest_client.get(
        "/api/v1/webhooks/events",
        params={
            "payment_record_id": ids["p1"],
            "status": "ignored_out_of_order",
            "event_type": "payment.authorized",
        },
        headers=_bearer(FULL_API_KEY),
    )
    assert res_e.status_code == 200
    assert [i["id"] for i in res_e.json()["items"]] == [ids["e3"]]


# ---------------------------------------------------------------------------
# Validation (422), Not Found (404), and Server Failure Safety (503 / 500)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/api/v1/payments", {"limit": "0"}),
        ("/api/v1/payments", {"limit": "101"}),
        ("/api/v1/payments", {"offset": "-1"}),
        ("/api/v1/payments", {"limit": "not-an-int"}),
        ("/api/v1/payments", {"status": "unknown_status"}),
        ("/api/v1/payments", {"currency": "inr"}),
        ("/api/v1/payments", {"provider": "bad provider!"}),
        ("/api/v1/payments", {"created_from": "2026-12-29T11:00:00"}),
        (
            "/api/v1/payments",
            {
                "created_from": "2026-12-30T00:00:00Z",
                "created_to": "2026-12-29T00:00:00Z",
            },
        ),
        ("/api/v1/payments", {"sort_order": "random"}),
        ("/api/v1/payments/not-a-valid-uuid", None),
        ("/api/v1/payments/not-a-valid-uuid/events", None),
        ("/api/v1/webhooks/events/not-a-valid-uuid", None),
        ("/api/v1/webhooks/events", {"status": "invalid"}),
        ("/api/v1/webhooks/events", {"payment_record_id": "bad-uuid"}),
        ("/api/v1/webhooks/events", {"received_from": "2026-12-29T11:00:00"}),
        (
            "/api/v1/webhooks/events",
            {
                "received_from": "2026-12-30T00:00:00Z",
                "received_to": "2026-12-29T00:00:00Z",
            },
        ),
    ],
)
def test_invalid_parameters_and_ids_return_consistent_422(
    rest_client: TestClient,
    path: str,
    params: dict[str, str] | None,
) -> None:
    res = rest_client.get(path, params=params, headers=_bearer(FULL_API_KEY))
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "validation_error"
    assert isinstance(body["error"]["details"], list)
    assert len(body["error"]["details"]) >= 1


@pytest.mark.parametrize(
    "missing_path",
    [
        f"/api/v1/payments/{uuid.uuid4()}",
        f"/api/v1/payments/{uuid.uuid4()}/events",
        f"/api/v1/webhooks/events/{uuid.uuid4()}",
    ],
)
def test_missing_resources_return_consistent_404(
    rest_client: TestClient,
    missing_path: str,
) -> None:
    res = rest_client.get(missing_path, headers=_bearer(FULL_API_KEY))
    assert res.status_code == 404
    body = res.json()
    assert body["error"]["code"] == "resource_not_found"
    assert body["error"]["details"] is None


def test_rest_database_failure_returns_safe_503_without_leaking_internals(
    rest_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_scope(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError(
            "SELECT * FROM payment_records",
            {},
            Exception("FATAL: password authentication failed for internal_ro_user"),
        )

    monkeypatch.setattr("app.db.repositories.session_scope", failing_scope)
    res = rest_client.get("/api/v1/payments", headers=_bearer(FULL_API_KEY))
    assert res.status_code == 503
    assert res.json() == {
        "error": {
            "code": "database_persistence_error",
            "message": "Unable to retrieve payment records.",
            "details": None,
        }
    }
    assert "internal_ro_user" not in res.text
    assert "OperationalError" not in res.text


def test_unexpected_exception_returns_safe_500_without_stack_trace(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        APP_ENV="testing",
        DATABASE_URL="sqlite:///:memory:",
        WEBHOOK_SIGNING_SECRET=WEBHOOK_KEY,
        API_ACCESS_KEY=FULL_API_KEY,
    )
    app = create_app(settings=settings, engine=migrated_engine)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("sensitive internal trace details")

    monkeypatch.setattr("app.api.v1.payments.list_payment_records", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        res = client.get("/api/v1/payments", headers=_bearer(FULL_API_KEY))

    assert res.status_code == 500
    assert res.json() == {
        "error": {
            "code": "internal_server_error",
            "message": "An unexpected internal error occurred.",
            "details": None,
        }
    }
    assert "sensitive internal trace details" not in res.text
