# Day 3 Completion Report — Idempotency Ledger & Duplicate Event Protection

**Date:** 25/12/2026 (IST)  
**Base Branch / Commit:** `feat/day-2-hmac-webhook-ingestion` @ `893da5b16ef53aef49bfbb32ff03fe107ad8ed78`  
**Day 3 Branch:** `feat/day-3-idempotency-ledger`  
**Scope:** Day 3 of 5 — Idempotency Key Design, Atomic Ledger Reservation & Webhook Persistence, Identical Duplicate Response Replay, Payload Mismatch Detection, Concurrency Safety, Migration `0002`, Documentation, and Automated Tests  

---

## 1. Pre-Implementation Checks

- Verified workspace directory and confirmed clean Git tree on `feat/day-2-hmac-webhook-ingestion`.
- Verified actual Day 2 commit hash from Git (`893da5b16ef53aef49bfbb32ff03fe107ad8ed78`) and confirmed both Day 1 (`d3bdaa8accaaaadc623a46d1308f9c68b440d58e`) and Day 2 (`893da5b16ef53aef49bfbb32ff03fe107ad8ed78`) match `origin` via `git ls-remote origin`.
- Created branch `feat/day-3-idempotency-ledger` directly from `feat/day-2-hmac-webhook-ingestion` without rewriting previous commits.

---

## 2. Implementation Summary

1. **Minimal Schema Extension & Migration (`0002_add_idempotency_response_body`):**
   - Day 1 `IdempotencyLedger` included `response_status_code` (`Integer`) but lacked a column to store the canonical response body for deterministic replay (especially once Day 4 transitions `webhook_events.status` downstream).
   - Added nullable `response_body: Text` on `IdempotencyLedger` via reversible Alembic revision `0002_add_idempotency_response_body` (`op.add_column` / `op.drop_column`), compatible with both PostgreSQL and SQLite `3.50.4`.
2. **Atomic Repository Operations (`app/db/repositories.py`) & SQLite WAL Concurrency (`app/db/session.py`):**
   - Replaced single-table Day 2 insertion with `create_webhook_event_with_ledger()`, which inserts `WebhookEvent` and `IdempotencyLedger` inside one `session_scope()` transaction without any pre-insert `SELECT`.
   - Enabled `PRAGMA journal_mode=WAL;` once on file-based SQLite engines alongside `PRAGMA foreign_keys=ON;` and `PRAGMA busy_timeout=...` so concurrent threads serialize cleanly without lock-upgrade deadlocks.
3. **Idempotency Domain Service (`app/services/idempotency.py`):**
   - Derives collision-free keys `<provider>:<provider_event_id>`, pre-constructs the canonical `202 Accepted` `WebhookIngestResponse` JSON snapshot, and attempts atomic reservation + persistence.
   - On DB unique constraint collision (`uq_webhook_events_provider_event_id` or `uq_idempotency_ledger_key`), rolls back the colliding transaction cleanly, reads the committed `IdempotencyLedger` record, and compares SHA-256 `request_hash` in constant time (`hmac.compare_digest()`).
4. **Endpoint & OpenAPI Updates (`app/api/v1/webhooks.py`):**
   - Preserved Day 2 HMAC verification, size guard, content-type check, strict payload validation, uniform `ErrorResponse`, and India locale formatting.
   - Identical duplicate deliveries replay the exact stored `202 Accepted` JSON response (`X-Idempotency-Replayed: true`); differing payloads return `409 Conflict` (`idempotency_payload_mismatch`).

---

## 3. New and Modified Files

### New files
- `alembic/versions/0002_add_idempotency_response_body.py`
- `app/services/__init__.py`
- `app/services/idempotency.py`
- `tests/test_idempotency.py`
- `DAY_3_COMPLETION_REPORT.md`

### Modified files
- `app/db/models.py` (added `response_body` column to `IdempotencyLedger`)
- `app/db/session.py` (enabled `PRAGMA journal_mode=WAL` for file-based SQLite engines)
- `app/db/repositories.py` (added atomic `create_webhook_event_with_ledger`, `get_idempotency_ledger_by_key`, `get_webhook_event_by_provider_event_id`, and expanded duplicate constraint markers)
- `app/api/v1/webhooks.py` (integrated `ingest_webhook_idempotently`, added `X-Idempotency-Replayed` response header and updated OpenAPI documentation)
- `tests/test_database_and_migrations.py` (verified `ADD COLUMN response_body TEXT` in offline PostgreSQL DDL)
- `tests/test_webhook_api.py` (updated `test_duplicate_provider_event_replays_original_response` from Day 2's temporary `409` duplicate rejection to Day 3's `202` replay contract)
- `README.md` (documented idempotency design, sequence diagram, duplicate/mismatch examples, and `0002` migration)

---

## 4. Idempotency Key Design

- **Key format:** `<normalized_provider>:<provider_event_id>` (e.g., `razorpay:evt_N9xK2mP7qL4nR8`).
- **Provider normalization:** `PaymentWebhookPayload` normalizes `provider` to lowercase `[a-z0-9_.-]{1,50}` (`:` is disallowed), guaranteeing injectivity across all `(provider, provider_event_id)` pairs within the 255-char `idempotency_key` column.
- **Database enforcement:** Backed by three unique constraints:
  - `uq_webhook_events_provider_event_id` on `webhook_events(provider, provider_event_id)`
  - `uq_idempotency_ledger_key` on `idempotency_ledger(idempotency_key)`
  - `uq_idempotency_ledger_webhook_event_id` on `idempotency_ledger(webhook_event_id)`

---

## 5. Database Schema & Migration Changes

- **Migration:** `0002_add_idempotency_response_body` (`revises = 0001_initial_webhook_schema`).
- **Change:** Adds nullable `response_body TEXT` column to `idempotency_ledger`. Existing tables and rows are preserved untouched.
- **Verification:**
  - `alembic current` -> `0002_add_idempotency_response_body (head)`
  - `alembic upgrade head` -> `ALEMBIC_EXIT=0`
  - Automated drift test verifies `upgrade head` -> ORM match -> `downgrade base` -> `upgrade head` across all tables, columns, constraints, and indexes, plus offline PostgreSQL DDL (`ALTER TABLE idempotency_ledger ADD COLUMN response_body TEXT`).

---

## 6. Transaction & Concurrency Strategy

1. **Single atomic unit of work:** `WebhookEvent` and `IdempotencyLedger` (including `status="completed"`, `response_status_code=202`, and serialized `response_body`) are inserted in one `session_scope()` transaction. If `IdempotencyLedger` fails after `WebhookEvent` flushes, the entire transaction rolls back — zero orphaned `webhook_events` or `idempotency_ledger` rows can ever exist.
2. **No check-then-insert race:** Write transactions execute direct `INSERT` statements without a prior `SELECT`.
   - On **PostgreSQL**, concurrent transactions inserting the same unique key block on the unique index row lock until the winner commits or aborts, then receive `IntegrityError` on commit.
   - On **SQLite**, skipping pre-insert `SELECT` avoids `SHARED -> RESERVED` lock-upgrade deadlocks, and `PRAGMA journal_mode=WAL` + `PRAGMA busy_timeout=10000` serialize writers cleanly while allowing non-blocking reads during duplicate replay.
3. **Read-only duplicate/mismatch resolution:** Identical duplicates and payload mismatches do not mutate `webhook_events` or `idempotency_ledger`, preserving original snapshots and avoiding write contention during retry storms.
4. **Transient abort safeguard:** If an `IntegrityError` occurs because a competing writer aborted right before commit (leaving no committed row), `ingest_webhook_idempotently` retries reservation once cleanly.

---

## 7. Duplicate & Payload Mismatch Behavior

- **First delivery:** Persists 1 `WebhookEvent` + 1 `IdempotencyLedger` row and returns `202 Accepted` with `X-Idempotency-Replayed: false`.
- **Identical duplicate (`202 Accepted`):** Re-authenticates HMAC signature, detects collision via DB constraint, confirms `request_hash == payload_hash` with `hmac.compare_digest()`, leaves DB rows unchanged, and returns the exact stored JSON response with `X-Idempotency-Replayed: true`.
- **Payload mismatch (`409 Conflict`):** Detects `request_hash != payload_hash`, leaves original `WebhookEvent` and `IdempotencyLedger` unchanged, and returns `409 Conflict` (`error.code = "idempotency_payload_mismatch"`) without leaking sensitive payload values.
- **In-progress entry (`409 Conflict`):** If a ledger row is `in_progress` with matching hash, returns `409 Conflict` (`idempotency_in_progress`).

---

## 8. API Request & Response Examples

### Request
```http
POST /api/v1/webhooks/payments HTTP/1.1
Content-Type: application/json
X-Webhook-Signature: sha256=<64-char hex HMAC-SHA256 digest>

{
  "provider": "razorpay",
  "event_id": "evt_N9xK2mP7qL4nR8",
  "event_type": "payment.captured",
  "payment_id": "pay_M8wT1yZ6bC3fH5",
  "amount_minor": 125050,
  "currency": "INR",
  "occurred_at": "2026-12-25T12:15:00+05:30",
  "event_sequence": 2,
  "data": {"loan_reference": "LN-SHOP-001"}
}
```

### First Delivery (`202 Accepted`, `X-Idempotency-Replayed: false`) & Duplicate Replay (`202 Accepted`, `X-Idempotency-Replayed: true`)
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

### Payload Mismatch (`409 Conflict`)
```json
{
  "error": {
    "code": "idempotency_payload_mismatch",
    "message": "A webhook event with this provider and event_id has already been received with a different payload.",
    "details": null
  }
}
```

---

## 9. Automated Test & Regression Results

Command run: `.\.venv\Scripts\python.exe -m pytest`

- **Result:** **`166 passed in 26.82s`** (`PYTEST_EXIT=0`, 0 failures).
- **Warnings:** 1 pre-existing system warning from `pytest-asyncio==0.24.0` regarding unset `asyncio_default_fixture_loop_scope`.
- **Day 1 & Day 2 regressions:** All Day 1 config, schema constraint, migration, and India locale tests pass; all Day 2 HMAC, auth-before-parse, validation, and DB failure safety tests pass (with `test_duplicate_provider_event_replays_original_response` updated to assert Day 3's `202` replay behavior).
- **Day 3 test coverage (`tests/test_idempotency.py`):**
  - Idempotency key normalization & delimiter protection.
  - First delivery linked `WebhookEvent` + `IdempotencyLedger` creation & stored `202` response snapshot.
  - Repeated identical deliveries replay exact JSON response without modifying either table, even if `webhook_events.status` changes downstream.
  - Semantic & 1-byte raw whitespace payload mismatches return `409` (`idempotency_payload_mismatch`), leak zero payload secrets, and leave original rows intact.
  - Same `event_id` across distinct providers creates distinct records; provider case variations normalize to the same idempotency identity.
  - Failed `IdempotencyLedger` insert rolls back `WebhookEvent` atomically (0 orphaned rows).
  - `in_progress` ledger state returns `409` (`idempotency_in_progress` on match, `idempotency_payload_mismatch` on mismatch).
  - 10-thread barrier-synchronized identical request concurrency race produces `10 x 202`, 1 unique body, `1` non-replayed + `9` replayed headers, and `1` DB row per table.
  - 8-thread barrier-synchronized mixed-payload race (`4` A + `4` B) produces `4 x 202`, `4 x 409`, and `1` DB row per table.

---

## 10. Git & GitHub Verification

- **Branch:** `feat/day-3-idempotency-ledger` (branched off Day 2 `893da5b16ef53aef49bfbb32ff03fe107ad8ed78`).
- **Commit message:** `feat: implement idempotent webhook processing`
- **Commit hash & push verification:** Recorded via `git rev-parse HEAD` and `git ls-remote origin refs/heads/feat/day-3-idempotency-ledger` upon committing and pushing (reported in the final Day 3 handoff message).

---

## 11. Remaining Limitations & Day 4–5 Scope Confirmation

1. **No payment processing or state transitions yet:** `payment_records` is still untouched (`webhook_events.payment_record_id` stays `NULL`) until Day 4 implements payment reconciliation and out-of-order handling.
2. **No retry workers or DLQ transitions yet:** Background retry scheduling, failure escalation, and dead-letter handling are deferred to Days 4–5.
3. **PostgreSQL live execution pending:** Verified live on SQLite `3.50.4` (including multi-threaded WAL concurrency) and via offline PostgreSQL DDL generation.

**Confirmation:** Day 4 and Day 5 features (payment state transitions, out-of-order event reconciliation, retry workers, and dead-letter processing) were **NOT** implemented.
