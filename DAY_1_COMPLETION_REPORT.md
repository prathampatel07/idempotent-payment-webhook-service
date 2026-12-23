# Day 1 Completion Report — Idempotent Payment Webhook Service

**Date:** 23/12/2026 (IST)  
**Branch:** `feat/day-1-database-foundation`  
**Scope:** Day 1 of 5 — Project Foundation, Database Architecture, Reversible Migrations, Configuration, India Locale Utilities, and Initial Tests  

---

## 1. Repository Inspection Findings

Before creating any files, the workspace at `Idempotent-Payment-webhook-service` was inspected:

- **Directory contents:** Completely empty (no source code, no README, no dependency manifests).
- **Git state:** Not initialized as a Git repository (no `.git`, no commits, no branches, no configured GitHub remote).
- **Pre-installed environment:** Python 3.13.6 with `fastapi==0.115.5`, `pydantic==2.10.3`, `pydantic-settings==2.6.1`, `python-dotenv==1.0.1`, `uvicorn==0.32.1`, `pytest==8.3.4`, `pytest-asyncio==0.24.0`, `httpx==0.28.0`, `tzdata==2025.3`, and built-in SQLite `3.50.4`. Node v24.14.1 and .NET SDK 10.0.201 were also present without project files; `go`, `psql`, and `sqlite3` CLI were not installed.

Because no existing implementation or Git history existed, nothing needed replacement, and a fresh Git repository was initialized directly on the dedicated feature branch `feat/day-1-database-foundation`.

---

## 2. Architecture Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Stack | Python 3.13 + FastAPI (Days 2–5) + Pydantic v2 + SQLAlchemy 2.1 + Alembic 1.20 | Matches pre-installed packages, offers strict type validation, raw body access for future HMAC verification, and dialect-portable ORM/migrations. |
| Environment isolation | `.venv` created with `--system-site-packages` | Reuses pre-installed FastAPI/Pydantic/pytest packages while isolating added `sqlalchemy==2.1.10`, `alembic==1.20.1`, and `Mako==1.4.3` inside gitignored `.venv/`. Full dependencies are declared in `pyproject.toml`. |
| Production vs. local DB | PostgreSQL-ready schema (`postgresql+psycopg://...`) with SQLite 3.50 supported for local dev/testing | Zero-dependency local testing and migration verification without requiring a running PostgreSQL server; `staging`/`production` reject SQLite in `Settings`. |
| Foreign keys on SQLite | `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout` executed on every connection | SQLite disables foreign key enforcement by default; enforcing it per connection guarantees test/dev parity with PostgreSQL. |
| Raw payload storage | `Text` (not dialect-specific JSON/JSONB) | Preserves exact raw webhook bytes/key ordering for future HMAC audit/debugging and behaves identically on SQLite and PostgreSQL. |
| Monetary representation | `BigInteger` minor units (paise) + `Decimal` helpers | Eliminates binary floating-point rounding bugs; `float` and `bool` are rejected in `app/core/locale.py`. |
| Timestamps | `UTCDateTime` (`DateTime(timezone=True)`) stored in UTC | Rejects naive datetimes on write, normalizes aware inputs to UTC, and restores UTC `tzinfo` on read from SQLite; IST (`Asia/Kolkata`) conversion happens strictly at presentation boundaries. |
| Scope discipline | No HMAC verification, ingestion API, worker, or retry handler implemented | Preserves Day 1 stop condition; all webhook security/processing logic is deferred to Days 2–5. |

---

## 3. Database Schema Design

Clean acyclic dependency graph (no circular foreign keys):

```text
payment_records  <--  webhook_events  <--  idempotency_ledger
```

### 3.1 `payment_records`
Canonical state projection per payment (supports micro-lending repayments and out-of-order protection):
- **Primary key:** `id` (`VARCHAR(36)`, UUID string)
- **Key columns:** `provider`, `provider_payment_id`, `loan_reference`, `merchant_reference`, `amount_minor` (`BIGINT`, paise), `currency` (`CHAR/VARCHAR(3)`, default `INR`), `current_status`, `last_event_id`, `last_event_type`, `last_event_occurred_at` (UTC), `last_event_sequence` (`BIGINT`), `version` (`INTEGER`, optimistic lock counter, default `1`), `created_at`, `updated_at`
- **Unique constraint:** `uq_payment_records_provider_payment_id` on `(provider, provider_payment_id)`
- **Check constraints:** non-empty `id`/`provider`/`provider_payment_id`, `amount_minor >= 0`, uppercase 3-char `currency`, valid `current_status` enum set (`pending`, `authorized`, `captured`, `failed`, `refund_pending`, `partially_refunded`, `refunded`, `disputed`), `last_event_sequence >= 0` (when set), `version >= 1`
- **Indexes:** `ix_payment_records_current_status`, `ix_payment_records_loan_reference`, `ix_payment_records_updated_at`

### 3.2 `webhook_events`
Audit trail and retry tracking for each unique incoming gateway event:
- **Primary key:** `id` (`VARCHAR(36)`)
- **Foreign key:** `payment_record_id -> payment_records.id` (`ON DELETE RESTRICT`, nullable until matched)
- **Key columns:** `provider`, `provider_event_id`, `provider_payment_id`, `event_type`, `payload_hash` (SHA-256 hex, 64 chars), `raw_payload`, `signature_header`, `signature_verified` (default `false`), `amount_minor` (nullable), `currency` (default `INR`), `status`, `processing_attempts` (default `0`), `max_attempts` (default `5`), `duplicate_count` (default `0`), `last_error_code`, `last_error_message`, `next_retry_at` (UTC), `provider_event_at` (UTC, required), `provider_event_sequence` (nullable `BIGINT`), `received_at` (UTC), `processed_at` (UTC), `created_at`, `updated_at`
- **Unique constraint:** `uq_webhook_events_provider_event_id` on `(provider, provider_event_id)`
- **Check constraints:** non-empty identifiers/type/raw payload, `length(payload_hash) = 64`, `amount_minor >= 0` (when set), uppercase 3-char `currency`, valid `status` enum set (`received`, `processing`, `processed`, `ignored_out_of_order`, `failed`, `dead_letter`), `processing_attempts >= 0`, `max_attempts >= 1`, `duplicate_count >= 0`, `provider_event_sequence >= 0` (when set)
- **Indexes:** `ix_webhook_events_status_next_retry_at`, `ix_webhook_events_provider_payment_event_at`, `ix_webhook_events_payment_record_id`, `ix_webhook_events_received_at`

### 3.3 `idempotency_ledger`
Database-enforced idempotency lock and outcome record tied 1:1 to `webhook_events`:
- **Primary key:** `id` (`VARCHAR(36)`)
- **Foreign key:** `webhook_event_id -> webhook_events.id` (`ON DELETE RESTRICT`)
- **Unique constraints:**
  - `uq_idempotency_ledger_key` on `(idempotency_key)`
  - `uq_idempotency_ledger_webhook_event_id` on `(webhook_event_id)`
- **Key columns:** `idempotency_key`, `webhook_event_id`, `provider`, `request_hash` (SHA-256 hex, 64 chars), `status`, `attempt_count` (default `1`), `last_error_code`, `last_error_message`, `response_status_code`, `locked_until` (UTC lease expiry), `expires_at` (UTC), `first_seen_at`, `last_seen_at`, `completed_at`, `created_at`, `updated_at`
- **Check constraints:** non-empty `id`/`idempotency_key`/`provider`, `length(request_hash) = 64`, valid `status` enum set (`in_progress`, `completed`, `failed_retryable`, `failed_permanent`), `attempt_count >= 1`, `response_status_code` in `100..599` (when set)
- **Indexes:** `ix_idempotency_ledger_status_locked_until`, `ix_idempotency_ledger_expires_at`

### 3.4 Planned Transaction Boundaries (for Days 2–3)
1. **Receipt & reservation transaction:** Insert/fetch `payment_records` row, insert `webhook_events`, and insert `idempotency_ledger` (`in_progress`) inside a single `session_scope()`. Unique constraint violations (`IntegrityError`) atomically signal duplicate deliveries without check-then-insert races.
2. **State transition transaction:** Compare incoming `(provider_event_at, provider_event_sequence)` against `payment_records.(last_event_occurred_at, last_event_sequence)`, apply optimistic locking via `version`, and update `payment_records`, `webhook_events`, and `idempotency_ledger` together.

---

## 4. Database Migrations

- **Tooling:** Alembic (`alembic.ini`, `alembic/env.py`, `alembic/script.py.mako`).
- **Revision:** `0001_initial_webhook_schema` (`alembic/versions/0001_initial_webhook_schema.py`).
- **Credential safety:** `sqlalchemy.url` is intentionally blank in `alembic.ini`; URLs are resolved at runtime from `DATABASE_URL` via `Settings` (or programmatic override during tests), avoiding secret leaks and `configparser` `%`-interpolation issues.
- **Reversibility:** `upgrade()` creates tables in parent-to-child order; `downgrade()` drops indexes and tables in child-to-parent order.
- **Verification performed:**
  - Clean `alembic upgrade head` -> `current` (`0001_initial_webhook_schema (head)`) -> `downgrade base` -> `upgrade head` succeeded (`ALEMBIC_EXIT=0`).
  - Automated drift test verifies migrated tables, columns, unique constraints, foreign keys, and indexes match `Base.metadata`.
  - Offline PostgreSQL SQL generation verified `CREATE TABLE`, `TIMESTAMP WITH TIME ZONE`, unique constraints, and clean `ck_<table>_<name>` check constraint names (no doubled prefixes or truncated identifiers).

---

## 5. Configuration & India Locale Foundation

- **`app/core/config.py`:** `Settings` (`pydantic-settings`) with no hardcoded secrets.
  - Defaults: `APP_ENV=development`, `DEBUG=false`, `DEFAULT_CURRENCY=INR`, `DEFAULT_TIMEZONE=Asia/Kolkata`, `DATE_FORMAT=%d/%m/%Y`, `WEBHOOK_SIGNING_SECRET=None`.
  - `staging`/`production` fail fast if `DATABASE_URL` is missing or SQLite, or if `WEBHOOK_SIGNING_SECRET` is missing or shorter than 32 characters.
  - `production` rejects `DEBUG=true`.
  - Rejects obvious placeholder/weak secrets in all environments.
  - Rejects invalid URL schemes, malformed ports, incomplete PostgreSQL URLs, non-`INR` currency, non-`Asia/Kolkata` timezone, non-`%d/%m/%Y` date format, and out-of-bounds retry/pool values.
  - `redacted_database_url` masks database passwords for safe logging; `WEBHOOK_SIGNING_SECRET` uses `SecretStr`.
- **`app/core/locale.py`:**
  - `utc_now()`, `ensure_utc()`, `to_ist()`, `format_date_ist()` (`DD/MM/YYYY`), `format_datetime_ist()` (`DD/MM/YYYY HH:MM:SS IST`); naive datetimes are rejected.
  - `to_minor_units()`, `from_minor_units()`, `format_indian_number()`, `format_inr()`, `format_inr_amount()` supporting lakh/crore grouping (e.g., `123456789` paise -> `₹12,34,567.89`) while rejecting `float`, `bool`, non-finite decimals, and implicit rounding of sub-paise inputs.

---

## 6. Test Results

Command run: `.\.venv\Scripts\python.exe -m pytest`

- **Result:** `104 passed in 9.44s` (`PYTEST_EXIT=0`, 0 failures).
- **Coverage breakdown:**
  - `tests/test_config.py` — defaults, staging/production safety rules, SQLite rejection in deployed envs, placeholder/short secrets, malformed URLs, invalid locale & numeric bounds, password redaction.
  - `tests/test_database_and_migrations.py` — connectivity, SQLite `PRAGMA foreign_keys=ON`, `session_scope` commit/rollback, `UTCDateTime` IST->UTC normalization & naive rejection, Alembic upgrade/downgrade/re-upgrade cycle, ORM-vs-migration schema drift check, offline PostgreSQL DDL generation.
  - `tests/test_schema_constraints.py` — happy-path full DAG and out-of-order timeline ordering, uniqueness on `(provider, provider_payment_id)`, `(provider, provider_event_id)`, `idempotency_key`, and 1:1 `webhook_event_id`, FK & `ON DELETE RESTRICT` enforcement, `CHECK` constraints across all 3 tables, `NOT NULL` required field enforcement.
  - `tests/test_locale.py` — UTC->IST midnight rollover, `DD/MM/YYYY` formatting, naive datetime rejection, exact `Decimal`/paise roundtrips, `float`/`bool`/sub-paise rejection, lakh/crore grouping, INR formatting variants.

---

## 7. Files Created

- `.gitignore`
- `.env.example`
- `pyproject.toml`
- `alembic.ini`
- `alembic/env.py`
- `alembic/script.py.mako`
- `alembic/versions/0001_initial_webhook_schema.py`
- `app/__init__.py`
- `app/core/__init__.py`
- `app/core/config.py`
- `app/core/locale.py`
- `app/db/__init__.py`
- `app/db/base.py`
- `app/db/types.py`
- `app/db/models.py`
- `app/db/session.py`
- `tests/conftest.py`
- `tests/test_config.py`
- `tests/test_database_and_migrations.py`
- `tests/test_locale.py`
- `tests/test_schema_constraints.py`
- `README.md`
- `DAY_1_COMPLETION_REPORT.md`

---

## 8. Known Limitations & Notes

1. **No GitHub remote configured:** The repository was empty and uninitialized, with no Git remote URL present. Changes are committed locally on `feat/day-1-database-foundation`; no remote was invented and no push was attempted. Please configure the GitHub remote URL so the branch can be pushed and verified.
2. **PostgreSQL runtime verification pending:** Migrations were verified live against SQLite `3.50.4` and via offline DDL generation for `postgresql+psycopg`. Live PostgreSQL execution requires a reachable PostgreSQL instance and installing the optional `postgres` extra (`psycopg[binary]`).
3. **One pre-existing system warning:** `pytest-asyncio==0.24.0` installed in the system Python emits a deprecation warning about `asyncio_default_fixture_loop_scope`; no async tests exist in Day 1.
4. **Deferred to Days 2–5:** HMAC signature verification, FastAPI webhook endpoints, duplicate response replay logic, out-of-order state-transition processor, retry scheduler/worker, and dead-letter handling.
5. **Minor refinement caught during testing:** Initial offline PostgreSQL DDL generation revealed Alembic prepended `ck_<table>_` onto already-prefixed check constraint names in `0001_initial_webhook_schema.py` and emitted a `path_separator` deprecation warning from `alembic.ini`. Both were fixed and covered by automated assertions before committing.
