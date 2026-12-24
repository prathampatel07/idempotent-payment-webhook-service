# Idempotent Payment Webhook Service

FinTech webhook service foundation for a micro-lending startup serving small shop owners in India. Designed to verify payment-gateway signatures and process webhook events exactly once under retries and out-of-order delivery.

> **Current status:** Day 2 of 5 complete — Secure Webhook Ingestion & Constant-Time HMAC-SHA256 Verification (`POST /api/v1/webhooks/payments`).
> Idempotency ledger deduplication, payment state transitions, out-of-order reconciliation, and retry workers are intentionally deferred to Days 3–5.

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
│       └── 0001_initial_webhook_schema.py
├── app/
│   ├── api/
│   │   ├── errors.py        # Uniform ErrorResponse envelope & handlers
│   │   └── v1/
│   │       └── webhooks.py  # POST /api/v1/webhooks/payments ingestion route
│   ├── core/
│   │   ├── config.py        # Safe env-based settings & validation
│   │   ├── locale.py        # IST timezone, DD/MM/YYYY, exact paise/INR formatting
│   │   └── security.py      # Constant-time HMAC-SHA256 verification & redaction
│   ├── db/
│   │   ├── base.py          # DeclarativeBase + deterministic naming convention
│   │   ├── models.py        # payment_records, webhook_events, idempotency_ledger
│   │   ├── repositories.py  # Transactional WebhookEvent persistence helpers
│   │   ├── session.py       # Engine factory & transaction boundary helpers
│   │   └── types.py         # UTCDateTime strict timezone-aware column type
│   ├── schemas/
│   │   └── webhook.py       # Provider-independent webhook & error schemas
│   └── main.py              # FastAPI app factory & OpenAPI integration
├── tests/
│   ├── conftest.py
│   ├── test_config.py
│   ├── test_database_and_migrations.py
│   ├── test_locale.py
│   ├── test_schema_constraints.py
│   ├── test_security_hmac.py
│   └── test_webhook_api.py
├── .env.example
├── alembic.ini
├── pyproject.toml
├── DAY_1_COMPLETION_REPORT.md
└── DAY_2_COMPLETION_REPORT.md
```

## Quick Start (Day 2)

```powershell
# 1. Copy example env file and set a real random WEBHOOK_SIGNING_SECRET (never commit .env)
Copy-Item .env.example .env

# 2. Apply database migrations
.\.venv\Scripts\alembic.exe upgrade head

# 3. Verify rollback & re-apply
.\.venv\Scripts\alembic.exe downgrade base
.\.venv\Scripts\alembic.exe upgrade head

# 4. Run test suite
.\.venv\Scripts\python.exe -m pytest

# 5. Start API locally (Swagger UI available at /docs in development)
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

## Webhook Signature Contract (Day 2)

- **Endpoint:** `POST /api/v1/webhooks/payments`
- **Header:** `X-Webhook-Signature: sha256=<64-char hex HMAC-SHA256 digest>`
- **Verification:** Computed over the exact raw HTTP request body bytes using `WEBHOOK_SIGNING_SECRET` and verified with `hmac.compare_digest()` before JSON parsing or database writes.

## India Locale & Monetary Conventions

- **Currency:** `INR` (`₹`), stored exclusively as integer minor units (paise) or `decimal.Decimal`. Floats are rejected.
- **Timestamps:** Stored as timezone-aware UTC (`UTCDateTime`); naive datetimes are rejected on write and converted to `Asia/Kolkata` (IST) only at presentation boundaries.
- **Dates:** Formatted as `DD/MM/YYYY` (`DD/MM/YYYY HH:MM:SS IST` for timestamps).
- **Number Formatting:** Indian grouping (lakh/crore, e.g., `₹12,34,567.89`).
