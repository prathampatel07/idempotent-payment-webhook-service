# Idempotent Payment Webhook Service

FinTech webhook service foundation for a micro-lending startup serving small shop owners in India. Designed to verify payment-gateway signatures and process webhook events exactly once under retries and out-of-order delivery.

> **Current status:** Day 4 of 5 complete — Operational REST API, Bearer Authentication & Scoped Authorization, Pagination, Filtering, Error Handling, and OpenAPI Documentation.
> Final integration QA & submission are deferred to Day 5.

## Stack

- **Runtime:** Python 3.12+ (developed on Python 3.13.6)
- **Framework (Days 2–5):** FastAPI + Pydantic v2
- **Database & Migrations:** SQLAlchemy 2.0 + Alembic (PostgreSQL-ready for production; SQLite 3.x supported for local dev and testing with `PRAGMA foreign_keys=ON`)
- **Configuration:** `pydantic-settings` with `SecretStr` and environment-aware safety validation
- **Testing:** `pytest`

## Project Structure

```text
.
├── alembic/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/
│       ├── 0001_initial_webhook_schema.py
│       └── 0002_add_idempotency_response_body.py
├── app/
│   ├── api/
│   │   ├── errors.py        # Uniform ErrorResponse envelope & handlers
│   │   └── v1/
│   │       ├── payments.py        # GET /api/v1/payments* REST endpoints
│   │       ├── webhook_events.py  # GET /api/v1/webhooks/events* REST endpoints
│   │       └── webhooks.py        # POST /api/v1/webhooks/payments ingestion route
│   ├── core/
│   │   ├── auth.py          # Constant-time Bearer auth & RBAC scopes (401/403)
│   │   ├── config.py        # Safe env-based settings & validation
│   │   ├── locale.py        # IST timezone, DD/MM/YYYY, exact paise/INR formatting
│   │   └── security.py      # Constant-time HMAC-SHA256 verification & redaction
│   ├── db/
│   │   ├── base.py          # DeclarativeBase + deterministic naming convention
│   │   ├── models.py        # payment_records, webhook_events, idempotency_ledger
│   │   ├── repositories.py  # Atomic writes & filtered/paginated queries
│   │   ├── session.py       # Engine factory (WAL/FKs) & transaction boundary helpers
│   │   └── types.py         # UTCDateTime strict timezone-aware column type
│   ├── schemas/
│   │   ├── api.py           # REST query filters, pagination, and detail schemas
│   │   └── webhook.py       # Provider-independent webhook & error schemas
│   ├── services/
│   │   └── idempotency.py   # Idempotency key derivation, replay & mismatch handling
│   └── main.py              # FastAPI app factory, /health, & OpenAPI integration
├── tests/
│   ├── conftest.py
│   ├── test_config.py
│   ├── test_database_and_migrations.py
│   ├── test_idempotency.py
│   ├── test_locale.py
│   ├── test_rest_api.py
│   ├── test_schema_constraints.py
│   ├── test_security_hmac.py
│   └── test_webhook_api.py
├── .env.example
├── alembic.ini
├── pyproject.toml
├── DAY_1_COMPLETION_REPORT.md
├── DAY_2_COMPLETION_REPORT.md
├── DAY_3_COMPLETION_REPORT.md
└── DAY_4_COMPLETION_REPORT.md
```

## Quick Start (Day 4)

```powershell
# 1. Copy example env file and set real random secrets (never commit .env)
Copy-Item .env.example .env

# 2. Apply database migrations (0001 + 0002)
.\.venv\Scripts\alembic.exe upgrade head

# 3. Verify rollback & re-apply
.\.venv\Scripts\alembic.exe downgrade base
.\.venv\Scripts\alembic.exe upgrade head

# 4. Run full test suite (Days 1–4)
.\.venv\Scripts\python.exe -m pytest

# 5. Start API locally (Swagger UI available at /docs in development)
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

## REST API & Authentication (Day 4)

- **Webhook ingestion (HMAC-SHA256):** `POST /api/v1/webhooks/payments` (`X-Webhook-Signature`)
- **Public liveness:** `GET /health`
- **Protected inspection endpoints (`Authorization: Bearer <api_key>`):**
  - `GET /api/v1/payments` (`payments:read`) — paginated, filterable by `provider`, `status`, `loan_reference`, `merchant_reference`, `provider_payment_id`, `currency`, `created_from`, `created_to`, `sort_order`.
  - `GET /api/v1/payments/{payment_id}` (`payments:read`) — single payment record by UUID.
  - `GET /api/v1/payments/{payment_id}/events` (`payments:read`) — paginated webhook events linked to a payment.
  - `GET /api/v1/webhooks/events` (`webhooks:read`) — paginated, filterable by `provider`, `status`, `event_type`, `provider_payment_id`, `payment_record_id`, `signature_verified`, `received_from`, `received_to`, `sort_order`.
  - `GET /api/v1/webhooks/events/{event_id}` (`webhooks:read`) — single webhook event + idempotency ledger summary (raw payloads omitted).
- **Scopes & Errors:** `API_ACCESS_KEY` grants `payments:read` + `webhooks:read`; `API_WEBHOOK_READONLY_KEY` grants `webhooks:read` only (`403 Forbidden` on `/api/v1/payments*`). Missing/invalid credentials return `401 Unauthorized` with `WWW-Authenticate: Bearer`. All errors return the standard `ErrorResponse` JSON structure.

## Webhook Signature Contract (Day 2)

- **Endpoint:** `POST /api/v1/webhooks/payments`
- **Header:** `X-Webhook-Signature: sha256=<64-char hex HMAC-SHA256 digest>`
- **Verification:** Computed over the exact raw HTTP request body bytes using `WEBHOOK_SIGNING_SECRET` and verified with `hmac.compare_digest()` before JSON parsing or database writes.

## Idempotency & Duplicate Protection (Day 3)

- **What idempotency means here:** Payment gateways frequently retry webhook deliveries after network timeouts or ambiguous responses. Every authenticated event must be accepted and recorded at most once so downstream loan-repayment processing never double-credits or double-processes a transaction.
- **Event identity:** Derived deterministically from the normalized provider and provider event ID (`<provider>:<provider_event_id>`, e.g., `razorpay:evt_N9xK2mP7qL4nR8`). Because `provider` allows only `[a-z0-9_.-]` (never `:`), the composite key is collision-free across providers.
- **Identical duplicates (`202 Accepted` replay):** When the same `(provider, event_id)` arrives with the identical raw SHA-256 payload hash, no new `webhook_events` or `idempotency_ledger` rows are created, existing records remain untouched, and the originally stored `202 Accepted` JSON response is replayed verbatim with `X-Idempotency-Replayed: true`.
- **Payload mismatch (`409 Conflict`):** When the same `(provider, event_id)` arrives with a different raw payload hash, the mismatch is detected via constant-time comparison (`hmac.compare_digest()`) against `idempotency_ledger.request_hash`, the original records are preserved unchanged, and the API returns `409 Conflict` (`error.code = "idempotency_payload_mismatch"`).
- **Concurrency & transaction safety:** Both `webhook_events` and `idempotency_ledger` (storing `response_status_code` and `response_body`) are inserted in a single atomic transaction without a racy pre-insert `SELECT`. Database uniqueness constraints (`uq_webhook_events_provider_event_id` and `uq_idempotency_ledger_key`) serialize concurrent writers (PostgreSQL unique-index locking; SQLite WAL mode + `busy_timeout` + direct insert), rolling back colliding transactions cleanly and replaying or rejecting from the committed ledger record.

```mermaid
sequenceDiagram
    participant GW as Payment Gateway
    participant API as FastAPI + HMAC Auth
    participant SVC as Idempotency Service
    participant DB as PostgreSQL / SQLite

    GW->>API: POST /api/v1/webhooks/payments + X-Webhook-Signature
    API->>API: Verify HMAC-SHA256 over exact raw bytes
    API->>SVC: Validate payload & compute SHA-256 hash
    SVC->>DB: Atomic TX: INSERT webhook_events + idempotency_ledger
    alt First delivery (unique key reserved)
        DB-->>SVC: Committed
        SVC-->>API: 202 Accepted (X-Idempotency-Replayed: false)
    else Unique constraint collision (duplicate or concurrent race)
        DB-->>SVC: IntegrityError -> Rollback (zero orphans)
        SVC->>DB: Read committed idempotency_ledger row
        alt SHA-256 request_hash matches
            SVC-->>API: Replay stored 202 Accepted (X-Idempotency-Replayed: true)
        else SHA-256 request_hash differs
            SVC-->>API: 409 Conflict (idempotency_payload_mismatch)
        end
    end
```

### Example Responses

**First delivery (`202 Accepted`, `X-Idempotency-Replayed: false`):**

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
    "provider_event_at_utc": "2026-12-25T06:45:00Z",
    "received_at_utc": "2026-12-25T06:45:01Z",
    "received_at_ist": "25/12/2026 12:15:01 IST"
  }
}
```

**Identical duplicate retry (`202 Accepted`, `X-Idempotency-Replayed: true`):**  
Returns the exact same JSON body above (including the original `event.id` and timestamps) without creating or modifying database rows.

**Payload mismatch (`409 Conflict`):**

```json
{
  "error": {
    "code": "idempotency_payload_mismatch",
    "message": "A webhook event with this provider and event_id has already been received with a different payload.",
    "details": null
  }
}
```

## India Locale & Monetary Conventions

- **Currency:** `INR` (`₹`), stored exclusively as integer minor units (paise) or `decimal.Decimal`. Floats are rejected.
- **Timestamps:** Stored as timezone-aware UTC (`UTCDateTime`); naive datetimes are rejected on write and converted to `Asia/Kolkata` (IST) only at presentation boundaries.
- **Dates:** Formatted as `DD/MM/YYYY` (`DD/MM/YYYY HH:MM:SS IST` for timestamps).
- **Number Formatting:** Indian grouping (lakh/crore, e.g., `₹12,34,567.89`).
