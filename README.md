# Idempotent Payment Webhook Service

Production-oriented FastAPI backend for a micro-lending startup serving small shop owners in India. It authenticates incoming payment-gateway webhooks via constant-time HMAC-SHA256 verification, prevents duplicate processing under retries and concurrent deliveries through a database-enforced idempotency ledger, reconciles payment states safely against out-of-order deliveries and transient failures, and exposes scoped Bearer-authenticated REST APIs with India locale (`INR` / `₹`, `Asia/Kolkata` IST) formatting.

> **Project status:** Days 1–4 implemented and Day 5 Part A (integration review, transactional payment event processing, end-to-end & concurrency tests, security review, and README updates) complete. Final Day 5 Part B audit & handoff remain reserved for the next session.

---

## Technology Stack

- **Runtime:** Python 3.12+ (developed and verified on Python 3.13.6)
- **Web Framework:** FastAPI 0.115 + Pydantic v2
- **Configuration:** `pydantic-settings` + `python-dotenv` (`SecretStr`, environment-aware safety checks)
- **ORM & Migrations:** SQLAlchemy 2.1 + Alembic 1.20
- **Databases:** PostgreSQL-compatible architecture (`postgresql+psycopg://...` required in `staging`/`production`); SQLite `3.50.4` (WAL mode + `PRAGMA foreign_keys=ON`) for local development and testing
- **Testing:** `pytest` + FastAPI `TestClient` (`httpx`)

---

## Architecture Overview

```text
Payment Gateway
   │  POST /api/v1/webhooks/payments
   │  Header: X-Webhook-Signature: sha256=<64-hex>
   ▼
[app/core/security.py] ── Constant-time HMAC-SHA256 check on exact raw bytes
   │                      (rejects 401 before JSON parsing or DB access)
   ▼
[app/services/idempotency.py] ── Atomic TX: INSERT webhook_events + idempotency_ledger
   │   ├── First delivery ──► 202 Accepted (X-Idempotency-Replayed: false)
   │   ├── Identical retry ─► Replay stored 202 Accepted (X-Idempotency-Replayed: true)
   │   └── Hash mismatch ───► 409 Conflict (idempotency_payload_mismatch)
   ▼
[app/services/payment_processor.py] ── Transactional event reconciliation
   │   ├── Advance PaymentRecord (optimistic version lock + SAVEPOINT race guard)
   │   ├── Out-of-order / regression ──► webhook_events.status = ignored_out_of_order
   │   ├── Transient failure ──────────► exponential backoff retry (status = failed)
   │   └── Exhausted / unsupported ────► dead_letter + failed_permanent
   ▼
[app/api/v1/{payments,webhook_events}.py] ── Bearer-authenticated REST inspection
```

### Database Dependency Graph

```text
payment_records  <──  webhook_events  <──  idempotency_ledger
```

- `payment_records`: Canonical payment state projection (`provider`, `provider_payment_id` unique pair, integer `amount_minor` paise, `current_status`, `last_event_occurred_at`, `last_event_sequence`, optimistic `version`).
- `webhook_events`: Immutable raw-payload & SHA-256 audit trail, signature status, retry metadata (`processing_attempts`, `max_attempts`, `next_retry_at`, `last_error_code`), and unique `(provider, provider_event_id)` constraint.
- `idempotency_ledger`: 1:1 database-enforced reservation and outcome store (`idempotency_key` unique `<provider>:<event_id>`, `request_hash`, `response_status_code`, `response_body`).

---

## Project Folder Structure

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
│   │   ├── errors.py                 # Consistent ErrorResponse envelope & handlers
│   │   └── v1/
│   │       ├── payments.py           # GET /api/v1/payments* REST endpoints
│   │       ├── webhook_events.py     # GET /api/v1/webhooks/events* REST endpoints
│   │       └── webhooks.py           # POST /api/v1/webhooks/payments ingestion route
│   ├── core/
│   │   ├── auth.py                   # Constant-time Bearer auth & RBAC scopes (401/403)
│   │   ├── config.py                 # Validated env settings & secret safeguards
│   │   ├── locale.py                 # Asia/Kolkata IST, DD/MM/YYYY, exact paise/INR formatting
│   │   └── security.py               # Constant-time HMAC-SHA256 verification & redaction
│   ├── db/
│   │   ├── base.py                   # DeclarativeBase + deterministic constraint naming
│   │   ├── models.py                 # PaymentRecord, WebhookEvent, IdempotencyLedger
│   │   ├── repositories.py           # Atomic writes & paginated/filtered queries
│   │   ├── session.py                # Engine factory (SQLite WAL/FKs, PG pool) & session_scope
│   │   └── types.py                  # UTCDateTime strict timezone-aware column type
│   ├── schemas/
│   │   ├── api.py                    # REST pagination, filter, and detail schemas
│   │   ├── common.py                 # Shared provider & currency validators
│   │   └── webhook.py                # Webhook payload, ingestion response, and error schemas
│   ├── services/
│   │   ├── idempotency.py            # Idempotency reservation, replay & mismatch detection
│   │   └── payment_processor.py      # Out-of-order guard, optimistic locking & retry processor
│   └── main.py                       # FastAPI app factory, security headers, /health & OpenAPI
├── tests/
│   ├── conftest.py
│   ├── test_config.py
│   ├── test_database_and_migrations.py
│   ├── test_e2e_integration.py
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

---

## Installation

```powershell
# 1. Create and activate a virtual environment (Python 3.12+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install runtime and development dependencies
pip install -e ".[dev]"

# Optional: install PostgreSQL driver when deploying or testing against PostgreSQL
pip install -e ".[postgres]"
```

---

## Environment Variable Configuration

Copy `.env.example` to `.env` (`.env` is gitignored — never commit real secrets) and generate strong random secrets (`python -c "import secrets; print(secrets.token_urlsafe(32))"`):

| Variable | Default (Dev) | Purpose & Validation Rules |
|---|---|---|
| `APP_NAME` | `Idempotent Payment Webhook Service` | Non-empty service display name |
| `APP_ENV` | `development` | `development`, `testing`, `staging`, or `production` (`DEBUG=true` forbidden in `production`) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` |
| `DATABASE_URL` | `sqlite:///./data/webhook_service.db` | Required in `staging`/`production`; SQLite is forbidden in `staging`/`production` |
| `WEBHOOK_SIGNING_SECRET` | `None` | HMAC-SHA256 key (`>= 16` chars dev, `>= 32` chars staging/prod); placeholders rejected; fails closed (`500`) if unset |
| `WEBHOOK_MAX_BODY_BYTES` | `1048576` | Raw request body cap (`1024`–`10485760` bytes) |
| `API_ACCESS_KEY` | `None` | Bearer key granting `payments:read` + `webhooks:read` (`>= 16`/`32` chars, placeholders rejected) |
| `API_WEBHOOK_READONLY_KEY` | `None` | Optional Bearer key granting `webhooks:read` only (`403` on `/api/v1/payments*`; must differ from `API_ACCESS_KEY`) |
| `WEBHOOK_MAX_RETRIES` | `5` | Maximum processing attempts before transitioning to `dead_letter` (`1`–`20`) |
| `WEBHOOK_LOCK_TIMEOUT_SECONDS` | `60` | Lock timeout configuration (`5`–`3600`) |
| `IDEMPOTENCY_RETENTION_DAYS` | `90` | Expiration window recorded on `idempotency_ledger.expires_at` (`1`–`3650`) |
| `DEFAULT_CURRENCY` | `INR` | Enforced India currency (`INR`) |
| `DEFAULT_TIMEZONE` | `Asia/Kolkata` | Enforced presentation timezone (`Asia/Kolkata`) |
| `DATE_FORMAT` | `%d/%m/%Y` | Enforced Indian presentation date format (`DD/MM/YYYY`) |

---

## Database Setup & Migrations

```powershell
# Inspect current revision and history
.\.venv\Scripts\alembic.exe current
.\.venv\Scripts\alembic.exe history --verbose

# Apply all migrations to head (0001_initial_webhook_schema -> 0002_add_idempotency_response_body)
.\.venv\Scripts\alembic.exe upgrade head

# Verify clean rollback (on empty/dev DBs only)
.\.venv\Scripts\alembic.exe downgrade base
.\.venv\Scripts\alembic.exe upgrade head
```

---

## Running the FastAPI Application

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

- **Swagger UI (dev/testing only):** `http://127.0.0.1:8000/docs` (disabled in `staging` and `production`)
- **OpenAPI JSON (dev/testing only):** `http://127.0.0.1:8000/openapi.json`
- **Health probe:** `GET http://127.0.0.1:8000/health`

> Note: Payment event reconciliation (`process_webhook_event` and `process_pending_webhook_events` in `app/services/payment_processor.py`) is implemented as a standalone transactional service layer ready for scheduled/worker invocation rather than spawning an implicit background daemon thread inside the web server.

---

## Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest
```

All tests use isolated temporary SQLite databases migrated via Alembic and test-only secrets.

---

## API Authentication Instructions

All operational inspection routes under `/api/v1/payments*` and `/api/v1/webhooks/events*` require an HTTP Bearer token:

```http
Authorization: Bearer <API_ACCESS_KEY or API_WEBHOOK_READONLY_KEY>
```

- **Missing, non-Bearer, or invalid tokens:** `401 Unauthorized` (`WWW-Authenticate: Bearer`, `error.code` = `missing_credentials`, `invalid_authentication_scheme`, or `invalid_credentials`).
- **Insufficient scope:** `403 Forbidden` (`error.code = "insufficient_permissions"`), e.g., when `API_WEBHOOK_READONLY_KEY` accesses `/api/v1/payments*`.
- **Unconfigured server keys:** Fails closed with `500` (`api_auth_configuration_error`).

---

## REST API Endpoints

| Method & Path | Auth | Description |
|---|---|---|
| `GET /health` | Public | Operational liveness check (`INR`, `Asia/Kolkata`, UTC & IST timestamps) |
| `POST /api/v1/webhooks/payments` | `X-Webhook-Signature` | Authenticate, validate, and idempotently ingest payment webhooks (`202` / `409`) |
| `GET /api/v1/payments` | Bearer (`payments:read`) | Paginated (`limit` 1–100, `offset`), filterable (`provider`, `status`, `loan_reference`, `merchant_reference`, `provider_payment_id`, `currency`, `created_from`, `created_to`, `sort_order`) payment records |
| `GET /api/v1/payments/{payment_id}` | Bearer (`payments:read`) | Single payment record by UUID (`404 resource_not_found`, `422` on non-UUID) |
| `GET /api/v1/payments/{payment_id}/events` | Bearer (`payments:read`) | Paginated webhook events linked to a payment record (`404` if payment missing) |
| `GET /api/v1/webhooks/events` | Bearer (`webhooks:read`) | Paginated, filterable (`provider`, `status`, `event_type`, `provider_payment_id`, `payment_record_id`, `signature_verified`, `received_from`, `received_to`, `sort_order`) webhook events |
| `GET /api/v1/webhooks/events/{event_id}` | Bearer (`webhooks:read`) | Single webhook event + idempotency summary by UUID (raw payload omitted) |

---

## Webhook Integration Instructions

1. **Compute signature:** Compute HMAC-SHA256 over the exact UTF-8 raw JSON request body bytes using `WEBHOOK_SIGNING_SECRET`, formatted as `X-Webhook-Signature: sha256=<64-char hex digest>`.
2. **Send `POST /api/v1/webhooks/payments`** with `Content-Type: application/json`:

```json
{
  "provider": "razorpay",
  "event_id": "evt_N9xK2mP7qL4nR8",
  "event_type": "payment.captured",
  "payment_id": "pay_M8wT1yZ6bC3fH5",
  "amount_minor": 125050,
  "currency": "INR",
  "occurred_at": "2026-12-30T11:45:00+05:30",
  "event_sequence": 2,
  "data": {
    "loan_reference": "LN-SHOP-001",
    "merchant_reference": "SHOP-001",
    "method": "upi"
  }
}
```

3. **Responses:**
   - **First delivery:** `202 Accepted` (`X-Idempotency-Replayed: false`) with UTC + IST timestamps and formatted INR (`₹1,250.50`).
   - **Identical retry:** `202 Accepted` (`X-Idempotency-Replayed: true`) replaying the original stored JSON response without duplicating records.
   - **Payload mismatch for same `(provider, event_id)`:** `409 Conflict` (`error.code = "idempotency_payload_mismatch"`).
   - **Auth/validation errors:** Uniform `{"error": {"code", "message", "details"}}` (`400`, `401`, `413`, `415`, `422`, `500`, `503`).

---

## India Locale & Monetary Conventions

- **Currency:** `INR` (`₹`), stored exclusively as integer minor units (paise) or `decimal.Decimal`. Floats and booleans are rejected.
- **Timestamps:** Stored as timezone-aware UTC (`UTCDateTime`); naive datetimes are rejected on write/filter inputs and converted to `Asia/Kolkata` (IST) for presentation (`DD/MM/YYYY HH:MM:SS IST`).
- **Number Formatting:** Indian lakh/crore grouping (e.g., `123456789` paise -> `₹12,34,567.89`).
