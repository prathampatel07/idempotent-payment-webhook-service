# Day 2 Completion Report — Secure Webhook Ingestion & HMAC Verification

**Date:** 24/12/2026 (IST)  
**Base Branch / Commit:** `feat/day-1-database-foundation` @ `d3bdaa8accaaaadc623a46d1308f9c68b440d58e`  
**Day 2 Branch:** `feat/day-2-hmac-webhook-ingestion`  
**Scope:** Day 2 of 5 — Constant-Time HMAC-SHA256 Verification, Provider-Independent Ingestion Endpoint, Request Validation, Consistent Error Handling, OpenAPI Documentation, and Automated Tests  

---

## 1. Pre-Implementation Checks

- Verified workspace directory and confirmed clean Git working tree on `feat/day-1-database-foundation` (`d3bdaa8accaaaadc623a46d1308f9c68b440d58e`).
- Verified `origin` remote (`https://github.com/prathampatel07/idempotent-payment-webhook-service`) contains the Day 1 commit `d3bdaa8accaaaadc623a46d1308f9c68b440d58e` via `git ls-remote origin`.
- Created branch `feat/day-2-hmac-webhook-ingestion` directly from the Day 1 commit without modifying or rewriting Day 1 history.

---

## 2. Implemented Features

1. **HMAC-SHA256 Verification Module (`app/core/security.py`):**
   - Verifies incoming signatures against exact raw HTTP request body bytes before any JSON parsing or database activity.
   - Compares normalized digests in constant time using `hmac.compare_digest()`.
   - Fails closed with `WebhookConfigurationError` (HTTP `500`) if `WEBHOOK_SIGNING_SECRET` is missing or empty — no insecure fallback secret exists.
   - Rejects missing, blank, wrong-scheme, wrong-length, or non-hex signatures with explicit domain errors (`MissingSignatureError`, `MalformedSignatureError`, `InvalidSignatureError`).
   - Redacts signatures via `redact_signature_header()` (`sha256=<first8>...<last4>`) and logs only non-sensitive metadata (`reason`, `body_bytes`, `header_present`) — never secrets, full signatures, raw payloads, or payment details.

2. **Provider-Independent Schemas & Error Envelope (`app/schemas/webhook.py`, `app/api/errors.py`):**
   - Defined `PaymentWebhookPayload` (`provider`, `event_id`, `event_type`, `payment_id`, `amount_minor` via `StrictInt`, `currency` defaulting to `INR`, timezone-aware `occurred_at` normalized to UTC, optional `event_sequence`, optional `data` dictionary, `extra="forbid"`).
   - Defined `WebhookIngestResponse` (`202 Accepted`) returning `amount_formatted` (`₹...`) and `received_at_ist` (`DD/MM/YYYY HH:MM:SS IST`) via Day 1 India locale helpers.
   - Standardized all HTTP/validation/database/unexpected failures behind `ErrorResponse` (`{"error": {"code", "message", "details"}}`) without exposing tracebacks, SQL statements, credentials, or echoed invalid inputs.

3. **Persistence Layer (`app/db/repositories.py`):**
   - Reused Day 1's `WebhookEvent` ORM model and `session_scope()` transaction boundary (`create_authenticated_webhook_event`).
   - Persists authenticated payloads with `raw_payload`, `payload_hash` (SHA-256 of exact raw bytes), `signature_verified=True`, redacted `signature_header`, and `status="received"`.
   - Maps unique constraint collisions on `(provider, provider_event_id)` to `DuplicateWebhookEventError` (`409 Conflict`) instead of silently discarding them, and maps other `SQLAlchemyError` failures to `DatabasePersistenceError` (`503 Service Unavailable`).

4. **FastAPI Application & Ingestion Endpoint (`app/main.py`, `app/api/v1/webhooks.py`):**
   - Implemented `POST /api/v1/webhooks/payments` with raw-body size limit (`WEBHOOK_MAX_BODY_BYTES`, default `1048576` bytes), pre-parse signature dependency (`verify_webhook_request`), `Content-Type` validation (`application/json` / `+json`), strict UTF-8 & JSON object validation, and Pydantic v2 validation.
   - Configured `create_app()` factory with OpenAPI schema registration for `PaymentWebhookPayload`, `X-Webhook-Signature` header docs, response models for all status codes, and environment-aware Swagger UI (`/docs` & `/openapi.json` enabled in `development`/`testing`, disabled in `staging`/`production`).

5. **Configuration Hardening (`.env.example`, `app/core/config.py`):**
   - Added a clearly labeled development-only example placeholder for `WEBHOOK_SIGNING_SECRET` and `WEBHOOK_MAX_BODY_BYTES` in `.env.example`.
   - Expanded `_PLACEHOLDER_SECRET_MARKERS` (`dev-only`, `dev_only`, `insecure`, `dummy`, `sample`, etc.) so neither production nor development can silently start with an insecure placeholder secret.

---

## 3. New and Modified Files

### New files
- `app/core/security.py`
- `app/schemas/__init__.py`
- `app/schemas/webhook.py`
- `app/db/repositories.py`
- `app/api/__init__.py`
- `app/api/errors.py`
- `app/api/v1/__init__.py`
- `app/api/v1/webhooks.py`
- `app/main.py`
- `tests/test_security_hmac.py`
- `tests/test_webhook_api.py`
- `DAY_2_COMPLETION_REPORT.md`

### Modified files
- `.env.example` (added development-only example secret placeholder and `WEBHOOK_MAX_BODY_BYTES`)
- `app/core/config.py` (added `WEBHOOK_MAX_BODY_BYTES` and additional placeholder secret markers)
- `tests/test_config.py` (added coverage for new placeholder markers and `WEBHOOK_MAX_BODY_BYTES` bounds)
- `README.md` (updated status, structure, quick start, and webhook signature contract)

---

## 4. HMAC Verification Design

- **Algorithm:** HMAC-SHA256 (`hashlib.sha256`).
- **Header:** `X-Webhook-Signature`
- **Format:** `sha256=<64-character hexadecimal digest>`
  - Must include the exact `sha256=` prefix and exactly 64 hex characters (`0-9a-fA-F`, normalized to lowercase before comparison).
  - Multi-segment strings, alternate schemes (`sha1=`, `sha512=`, `SHA256=`), and bare hex digests are rejected with `401 Unauthorized` (`malformed_signature`).
- **Execution Order:**
  1. Enforce `WEBHOOK_MAX_BODY_BYTES` on raw request bytes (`413` if exceeded).
  2. Fail closed if `WEBHOOK_SIGNING_SECRET` is unset (`500`).
  3. Validate `X-Webhook-Signature` format (`401` if missing/malformed).
  4. Compute expected HMAC-SHA256 digest over exact raw `bytes` and compare via `hmac.compare_digest()` (`401` if mismatch).
  5. Only after verification succeeds: check `Content-Type`, decode UTF-8, parse JSON, validate `PaymentWebhookPayload`, and open a database transaction.

---

## 5. Endpoint Details & Examples

- **Method & Path:** `POST /api/v1/webhooks/payments`
- **Required Header:** `X-Webhook-Signature: sha256=<64-char hex digest>`
- **Content-Type:** `application/json` (or `application/*+json`)

### Request Example
```http
POST /api/v1/webhooks/payments HTTP/1.1
Content-Type: application/json
X-Webhook-Signature: sha256=3c2f8a1b9d4e7f0123456789abcdef0123456789abcdef0123456789abcdef01

{
  "provider": "razorpay",
  "event_id": "evt_N9xK2mP7qL4nR8",
  "event_type": "payment.captured",
  "payment_id": "pay_M8wT1yZ6bC3fH5",
  "amount_minor": 125050,
  "currency": "INR",
  "occurred_at": "2026-12-24T13:50:00+05:30",
  "event_sequence": 2,
  "data": {
    "loan_reference": "LN-SHOP-101",
    "merchant_reference": "SHOP-101",
    "method": "upi"
  }
}
```

### Success Response (`202 Accepted`)
```json
{
  "status": "accepted",
  "message": "Webhook authenticated and recorded for processing.",
  "event": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "provider": "razorpay",
    "provider_event_id": "evt_N9xK2mP7qL4nR8",
    "provider_payment_id": "pay_M8wT1yZ6bC3fH5",
    "event_type": "payment.captured",
    "amount_minor": 125050,
    "currency": "INR",
    "amount_formatted": "₹1,250.50",
    "status": "received",
    "signature_verified": true,
    "provider_event_at_utc": "2026-12-24T08:20:00Z",
    "received_at_utc": "2026-12-24T08:20:01Z",
    "received_at_ist": "24/12/2026 13:50:01 IST"
  }
}
```

### Error Response Example (`401 Unauthorized`)
```json
{
  "error": {
    "code": "invalid_signature",
    "message": "Webhook signature verification failed.",
    "details": null
  }
}
```

---

## 6. Database Changes

- **None.** Day 2 reuses the Day 1 schema (`0001_initial_webhook_schema`: `payment_records`, `webhook_events`, `idempotency_ledger`) with zero migrations added or altered.
- `alembic current` confirmed `0001_initial_webhook_schema (head)`.
- `alembic upgrade head` completed cleanly (`ALEMBIC_EXIT=0`).

---

## 7. Automated Test Cases & Results

Command run: `.\.venv\Scripts\python.exe -m pytest`

- **Result:** **`154 passed in 22.77s`** (`PYTEST_EXIT=0`, 0 failures).
- **Day 1 regression coverage (104 tests):** All Day 1 config, database/migration, schema constraint, and India locale tests continue to pass unchanged, plus expanded placeholder secret & body-size config validation checks.
- **Day 2 HMAC unit tests (`tests/test_security_hmac.py`):**
  - Valid lowercase & uppercase hex signatures accepted with redacted summary returned.
  - Incorrect digest, missing/blank header, and 9 malformed header variants rejected.
  - Single-byte content/whitespace modification and JSON key-reordering break verification (proving exact raw byte verification).
  - Spy test verifies `hmac.compare_digest()` is invoked with ASCII byte digests.
  - Unset/empty secret fails closed (`WebhookConfigurationError`).
  - Log capture confirms secrets, full digests, and sensitive payload values never appear in logs.
- **Day 2 API & OpenAPI tests (`tests/test_webhook_api.py`):**
  - Valid signed request persists exact raw payload, SHA-256 `payload_hash`, UTC `provider_event_at`, `signature_verified=True`, redacted `signature_header`, and returns `202` with `₹1,250.50` and IST timestamp.
  - Invalid/missing/malformed signatures return `401` and create zero DB rows (including when paired with invalid JSON).
  - Malformed/empty/invalid-UTF-8 JSON returns `400`; unsupported `Content-Type` returns `415`; oversized body returns `413`; non-object JSON, missing required fields, float/bool/negative `amount_minor`, lowercase `currency`, naive `occurred_at`, and extra top-level fields return `422` with zero DB rows.
  - Duplicate `(provider, provider_event_id)` returns safe `409` (`duplicate_webhook_event`).
  - Unconfigured signing secret returns safe `500`; mocked SQLAlchemy `OperationalError` returns safe `503` without leaking SQL, usernames, or error traces.

---

## 8. API Documentation Verification

- Verified `app.main:app` startup and `GET /openapi.json` (`200 OK`) directly and via automated tests.
- Verified `GET /docs` returns `200 OK` Swagger UI in development/testing, and `404` when `APP_ENV=production`.
- Verified OpenAPI schema exposes `POST /api/v1/webhooks/payments`, `X-Webhook-Signature` header parameter, `PaymentWebhookPayload` schema + example, `WebhookIngestResponse`, and `ErrorResponse` for status codes `202`, `400`, `401`, `409`, `413`, `415`, `422`, `500`, and `503`.

---

## 9. Security Checks

- No real secrets in code, `.env.example`, or tests; `.env` remains untracked and gitignored.
- No hardcoded fallback secret; server fails closed (`500`) if `WEBHOOK_SIGNING_SECRET` is unset and rejects weak/placeholder values in `Settings`.
- Constant-time digest comparison via `hmac.compare_digest()` executes before JSON parsing or DB writes.
- Sensitive payment fields, raw signatures, secrets, SQL queries, and tracebacks are excluded from logs and API error responses.

---

## 10. Git & GitHub Verification

- **Branch:** `feat/day-2-hmac-webhook-ingestion` (created from Day 1 `d3bdaa8accaaaadc623a46d1308f9c68b440d58e`).
- **Planned commit message:** `feat: implement secure HMAC webhook ingestion`
- **Commit hash & remote push verification:** Recorded after committing and running `git push -u origin feat/day-2-hmac-webhook-ingestion` and `git ls-remote origin refs/heads/feat/day-2-hmac-webhook-ingestion` (reported in the final Day 2 handoff message so this committed file never guesses a commit hash).

---

## 11. Remaining Limitations & Day 3–5 Scope Confirmation

1. **Duplicate deliveries return `409 Conflict` in Day 2:** Full idempotency ledger reservation, replay of prior `2xx` responses, and payload-mismatch conflict detection belong to Day 3.
2. **No payment processing or state transitions yet:** `payment_records` and `idempotency_ledger` are preserved untouched; `webhook_events.payment_record_id` remains `NULL` until Day 3–4 processing is implemented.
3. **No retry workers or DLQ transitions yet:** Background retries, exponential backoff, and out-of-order reconciliation are deferred to Days 4–5.
4. **PostgreSQL live execution pending:** Verified against SQLite `3.50.4` and offline PostgreSQL DDL generation (`Day 1`); live PostgreSQL validation requires a reachable Postgres instance with `psycopg[binary]`.

**Confirmation:** Day 3–5 functionality (idempotency ledger deduplication, payment state transitions, out-of-order reconciliation, retry workers, and dead-letter handling) was **NOT** implemented.
