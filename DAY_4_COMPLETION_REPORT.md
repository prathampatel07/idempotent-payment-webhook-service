# Day 4 Completion Report — REST API Development, Authentication & API Quality

**Date:** 29/12/2026 (IST)  
**Branch:** `feat/day-3-idempotency-ledger` (built cleanly atop Day 3 commit `952145b2dd588e8c59e7cc37a266e9a43e845a8e`)  
**Scope:** Day 4 of 5 — Operational REST APIs, Constant-Time Bearer Authentication & Scope Authorization, Request Validation, Pagination, Filtering, Error Handling, OpenAPI Documentation, and Automated Tests  

---

## 1. Pre-Implementation Checks

- Verified clean Git state on `feat/day-3-idempotency-ledger` matching `origin/feat/day-3-idempotency-ledger` at `952145b2dd588e8c59e7cc37a266e9a43e845a8e`.
- Verified `alembic current` at `0002_add_idempotency_response_body (head)`.
- Inspected existing routers, error handlers, repositories, schemas, and `Settings` so Day 1–3 contracts and tests remained 100% preserved.

---

## 2. Features Implemented & API Endpoints

| Method & Path | Auth / Scope | Purpose |
|---|---|---|
| `GET /health` | Public | Non-sensitive operational liveness probe returning `INR`, `Asia/Kolkata`, UTC timestamp, and IST timestamp (`DD/MM/YYYY HH:MM:SS IST`). |
| `POST /api/v1/webhooks/payments` | `X-Webhook-Signature` (HMAC-SHA256) | Preserved Day 2–3 webhook ingestion and idempotent replay endpoint unchanged. |
| `GET /api/v1/payments` | Bearer (`payments:read`) | Paginated, filterable listing of canonical `payment_records` with integer `amount_minor`, `amount_formatted` (`₹` lakh/crore grouping), UTC and IST timestamps. |
| `GET /api/v1/payments/{payment_id}` | Bearer (`payments:read`) | Retrieve a single `PaymentRecord` by UUID (`404 resource_not_found` if absent, `422` if malformed UUID). |
| `GET /api/v1/payments/{payment_id}/events` | Bearer (`payments:read`) | Paginated listing of `webhook_events` associated with a `payment_record_id` (`404` if parent payment does not exist). |
| `GET /api/v1/webhooks/events` | Bearer (`webhooks:read`) | Paginated, filterable listing of ingested `webhook_events` with attached non-sensitive `idempotency` summary (raw payloads omitted). |
| `GET /api/v1/webhooks/events/{event_id}` | Bearer (`webhooks:read`) | Retrieve a single `WebhookEvent` + `IdempotencyLedger` summary by UUID (`404` if absent, `422` if malformed UUID). |

---

## 3. Authentication & Authorization Mechanism

- **Module:** `app/core/auth.py` (`HTTPBearer(auto_error=False)` security scheme named `BearerApiKey` in OpenAPI).
- **Configured keys (`app/core/config.py`, `.env.example`):**
  - `API_ACCESS_KEY` (`SecretStr`): grants `ops_reader` role with scopes `{"payments:read", "webhooks:read"}`.
  - `API_WEBHOOK_READONLY_KEY` (`SecretStr`): grants `webhook_auditor` role with scope `{"webhooks:read"}` only.
  - Shared `_validate_secret_strength()` helper enforces minimum key lengths (`>= 32` chars in `staging`/`production`, `>= 16` in `development`/`testing`), rejects placeholder markers, and forbids `API_ACCESS_KEY == API_WEBHOOK_READONLY_KEY`.
- **Verification & Fail-Closed Behavior:**
  - If no API keys are configured, protected routes fail closed with `500` (`api_auth_configuration_error`).
  - Missing header, non-`Bearer` scheme, or blank token returns `401 Unauthorized` (`WWW-Authenticate: Bearer`).
  - Credentials are SHA-256 digested to fixed 32-byte buffers and compared against all configured keys via `hmac.compare_digest()` without early-exit short-circuiting. Invalid credentials return `401 Unauthorized` (`invalid_credentials`).
  - Authenticated callers lacking a required scope (e.g. `API_WEBHOOK_READONLY_KEY` hitting `/api/v1/payments*`) receive `403 Forbidden` (`insufficient_permissions`).
  - API keys and attempted tokens are never logged or included in error responses.

---

## 4. Validation, Filtering & Pagination Details

- **Pagination (`PaginationParams`, `PaginationMeta`):**
  - Query parameters: `limit` (`1 <= limit <= 100`, default `20`), `offset` (`0 <= offset <= 100000`, default `0`).
  - Metadata returned: `total`, `limit`, `offset`, `count`, `has_next`, `has_previous`.
  - Deterministic sorting (`created_at, id` on payments; `received_at, id` on webhook events) prevents drift across pages.
- **Filtering (`PaymentFilterParams`, `WebhookEventFilterParams`):**
  - **Payments:** `provider` (case-normalized `[a-z0-9_.-]`), `status` (`PaymentStatus` enum), `loan_reference`, `merchant_reference`, `provider_payment_id`, `currency` (`^[A-Z]{3}$`), `created_from`, `created_to`, `sort_order` (`asc` | `desc`).
  - **Webhook events:** `provider`, `status` (`WebhookEventStatus` enum), `event_type`, `provider_payment_id`, `payment_record_id` (UUID), `signature_verified` (`bool`), `received_from`, `received_to`, `sort_order`.
  - Timezone-aware lower/upper bounds normalize to UTC (`ensure_utc`); naive datetimes and inverted ranges (`from > to`) are rejected with `422 validation_error`.
  - Malformed path UUIDs (`payment_id`, `event_id`) fail fast with `422 validation_error`.

---

## 5. Error-Handling Improvements (`app/api/errors.py`)

- Added optional `headers` support on `WebhookAPIError` so `401` responses include `WWW-Authenticate: Bearer`.
- Registered centralized exception handlers for `DatabasePersistenceError` (`503 database_persistence_error`) and direct `pydantic.ValidationError` (`422 validation_error`) in addition to `RequestValidationError`, `SignatureVerificationError`, `WebhookConfigurationError`, `StarletteHTTPException`, and fallback `Exception` (`500 internal_server_error`).
- Validation error details omit raw caller input values; database and unexpected errors redact SQL statements, usernames, credentials, and stack traces.

---

## 6. India-Friendly Formatting

- Extracted shared `format_optional_datetime_ist()` and `format_currency_minor()` helpers in `app/core/locale.py` (reused by both `app/schemas/webhook.py` and `app/schemas/api.py`).
- All stored amounts remain exact integer minor units (`amount_minor` paise); responses provide `amount_formatted` using Indian lakh/crore grouping (`₹12,34,567.89`).
- All stored timestamps remain timezone-aware UTC (`*_utc`), accompanied by `*_ist` (`DD/MM/YYYY HH:MM:SS IST` in `Asia/Kolkata`).

---

## 7. Automated Test Results

- **Bytecode compilation** (`.\.venv\Scripts\python.exe -m compileall -q app tests`): `COMPILE_EXIT=0`.
- **Full pytest suite** (`.\.venv\Scripts\python.exe -m pytest`): **`205 passed in 26.90s`** (`PYTEST_EXIT=0`, **0 failed**).
  - Pre-existing system warning: `pytest-asyncio==0.24.0` deprecation warning for unset `asyncio_default_fixture_loop_scope`.
- **Alembic verification** (`alembic current`): `0002_add_idempotency_response_body (head)` (`ALEMBIC_EXIT=0`).
- **OpenAPI / Swagger verification:** Confirmed `/docs` (`200`), `/openapi.json` (`200`, `BearerApiKey` security scheme + all 7 paths documented), and `/health` (`200`, `INR`, `Asia/Kolkata`).
- **Day 4 test coverage (`tests/test_rest_api.py` + `tests/test_config.py`):**
  - Public `/health` check & OpenAPI/Swagger verification.
  - `401` checks across all 5 protected endpoints (missing header, non-Bearer scheme, blank token, bad token) + `WWW-Authenticate: Bearer`.
  - Constant-time `hmac.compare_digest` spy check confirming all configured keys are checked without short-circuiting and zero credentials appear in logs.
  - `403` scope enforcement (`API_WEBHOOK_READONLY_KEY` allowed on `/api/v1/webhooks/events*`, forbidden on `/api/v1/payments*`).
  - Fail-closed `500` when API keys are unconfigured; config validation tests for placeholder/short/duplicate API keys.
  - End-to-end webhook ingestion -> `GET /api/v1/webhooks/events/{id}` inspection, INR formatting (`₹12,34,567.89`), IST timestamps, `raw_payload` redaction.
  - Pagination (`limit`, `offset`, `has_next`, `has_previous`, past-end empty pages), sorting (`asc`/`desc`), and multi-criteria + IST date-range filtering.
  - `422` invalid param/UUID/range/enum matrix (`17` parameterized cases), `404` missing resource checks (`3` cases), safe `503` DB outage masking, and safe `500` unexpected exception masking.

---

## 8. Files Added & Modified

### New files
- `app/core/auth.py`
- `app/schemas/api.py`
- `app/api/v1/payments.py`
- `app/api/v1/webhook_events.py`
- `tests/test_rest_api.py`
- `DAY_4_COMPLETION_REPORT.md`

### Modified files
- `.env.example` (added `API_ACCESS_KEY` and `API_WEBHOOK_READONLY_KEY` placeholders)
- `app/core/config.py` (added `API_ACCESS_KEY`, `API_WEBHOOK_READONLY_KEY`, shared `_validate_secret_strength`, and distinct-key validation)
- `app/core/locale.py` (added `format_optional_datetime_ist` and `format_currency_minor`)
- `app/schemas/webhook.py` (reused `format_currency_minor`)
- `app/api/errors.py` (added `headers` on `WebhookAPIError`, `DatabasePersistenceError` and `ValidationError` handlers)
- `app/db/repositories.py` (added `list_payment_records`, `get_payment_record_by_id`, `list_webhook_events`, `get_webhook_event_by_id`)
- `app/main.py` (mounted REST routers, `/health`, and updated OpenAPI description)
- `tests/test_config.py` (added API key validation tests)
- `README.md` (documented Day 4 REST APIs, auth scopes, and structure)

---

## 9. Confirmation & Remaining Items

- **Day 1–Day 3 intact:** All 166 Day 1–3 tests remain unmodified (except adding Day 4 config tests in `test_config.py`) and continue passing within the 205-test suite.
- **No Day 5 tasks started:** Day 5 integration QA, deployment polish, and final submission remain untouched.
- **Git commit hash & GitHub push status:** Recorded in the final Day 4 handoff message upon committing and pushing to `origin/feat/day-3-idempotency-ledger`.
