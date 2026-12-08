# Firm Payments Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a runnable bulk internal-firm payment API with exact cents, atomic PostgreSQL transactions, concurrency-safe row locking, migrations, sample data, Compose, and smoke tests.

**Architecture:** FastAPI validates a strict request then calls a small async SQLAlchemy Core service. The service locks all unique participating firm rows in stable ID order, checks balances and BIGINT bounds, updates aggregated deltas, inserts individual payments, and commits before returning. PostgreSQL owns shared concurrency coordination across instances.

**Tech Stack:** Python 3.12+, FastAPI, Pydantic Settings, SQLAlchemy 2 async Core, Psycopg 3, PostgreSQL, Alembic, pytest, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-08-firm-payments-design.md`; source challenge: `/Users/wignorbo/Downloads/TA Firm Payments.pdf`.

## Global Constraints

- Default batch limit is 1,000 payments and is configurable.
- PostgreSQL host port defaults to 5433 and is configurable to avoid the existing unrelated service on 5432.
- Currency input is a positive USD decimal string with at most two fractional digits.
- Persist money as signed BIGINT cents; reject sums and resulting balances outside the valid nonnegative BIGINT range before writes.
- Reject empty batches and payer-to-self payments.
- Return 422 for unknown firms with a distinct error code.
- Retain one payments row per input entry; aggregate balance changes per firm.
- Use one READ COMMITTED transaction with deterministic firm-ID row locking.
- Retry the whole transaction once only for a confirmed PostgreSQL deadlock; never retry ambiguous commit errors.
- Configure connection-pool and database timeout settings.
- Authentication remains out of scope. An optional payer-scoped idempotency key stores a successful outcome in the same transaction as the payment.
- Claim idempotency keys before the ordered firm locks; never internally replay an ambiguous commit, and instruct clients to retry such requests with the same key.
- Do not stage or commit changes; leave the pre-existing staged IDE files and index intact for review.

## Follow-up Decision: Idempotency

The original implementation plan excluded idempotency to keep the challenge focused on atomic balance updates and deterministic firm locking. Review of the ambiguous-commit behavior changed that scope decision: if PostgreSQL commits but the API loses the acknowledgment, an unkeyed retry can create a second transfer. The service now supports an optional `Idempotency-Key` so the client can safely resolve either possible outcome with a retry. The transactional key claim comes before firm locking, its table has no firm foreign key that could take a hidden lock, and the original firm-ID lock order remains unchanged. Requests without a key preserve the original flow.

The follow-up coverage checks both commit-boundary outcomes (committed with a lost acknowledgment, and rolled back with an unknown outcome), requires a same-key retry to leave exactly one successful transfer, and verifies that payee, description, amount, and payment order participate in fingerprint comparison while canonical UUIDs and equivalent valid amount strings replay.

## Review Focus

- Invalid decimal text, zero/negative values, too many fractional digits, and BIGINT overflow must be rejected before writes; cover parser and endpoint validation.
- A recipient balance near BIGINT max must fail atomically without creating payment rows; cover PostgreSQL integration.
- Unknown payer/payee UUIDs and self-payments must return 422 with distinct error codes and no writes; cover API tests.
- Concurrent requests with shared payees and reversed payer/payee roles must not lose credits or overspend; cover real PostgreSQL concurrency tests.
- A confirmed `40P01` is retried once, while pool/lock/statement errors and ambiguous commit outcomes are never retried internally; cover retry classification and transaction tests.
- A keyed retry after an ambiguous commit is safe whether the original transaction committed or rolled back; simulate the failure at the commit boundary and assert exactly one transfer after retry.
- Fingerprints distinguish changed payees, descriptions, amounts, and payment order while normalizing UUIDs and equivalent valid decimal strings.

---

### Task 1: Project setup and configurable settings

**Files:**
- Modify: `pyproject.toml`
- Create: `src/firm_payments/__init__.py`
- Create: `src/firm_payments/settings.py`
- Create: `tests/test_settings.py`

**Interfaces:**
- Produces `Settings` with database URL, batch limit, pool size, max overflow, pool timeout, lock timeout, and statement timeout fields.
- Default batch limit is 1000; timeout and pool settings have safe documented defaults and environment overrides.

- [x] Write tests for defaults, environment overrides, positive bounds, and `lock_timeout < statement_timeout`.
- [x] Run `pytest tests/test_settings.py -q` and confirm failure because settings do not exist.
- [x] Add package/development dependencies and typed Pydantic Settings with validation.
- [x] Run the settings tests and validate the dependency lock through `uv sync` and the Docker build.

### Task 2: PostgreSQL schema, migration, and demo seed

**Files:**
- Create: `src/firm_payments/tables.py`
- Create: `src/firm_payments/db.py`
- Create: `alembic.ini`
- Create: `alembic/env.py`
- Create: `alembic/versions/0001_create_firms_and_payments.py`
- Create: `src/firm_payments/seed.py`
- Create: `compose.yaml` with PostgreSQL only (the API service is added in Task 5)
- Create: `tests/test_schema.py`

**Interfaces:**
- Core metadata defines `firms` and `payments` with BIGINT cents, primary keys, unique UUID, foreign keys, nonnegative balance, positive amount, and no-self-payment constraint.
- Database factory creates an async psycopg engine from `Settings`, including configurable pool settings and PostgreSQL lock/statement timeouts.
- Demo seed uses the challenge's three firms and is limited to the local sample database.

- [x] Write PostgreSQL-backed schema tests for constraints, table creation via Alembic, and sample seed values.
- [x] Run the tests against Compose PostgreSQL and confirm failure before migration/schema exists.
- [x] Implement Core metadata, engine creation/disposal, Alembic migration, and idempotent demo seed.
- [x] Run migration/schema/seed tests and verify migration upgrade is repeatable.

### Task 3: Exact request parsing and transactional payment service

**Files:**
- Create: `src/firm_payments/payments.py`
- Create: `src/firm_payments/errors.py`
- Create: `tests/test_money.py`
- Create: `tests/test_payments.py`

**Interfaces:**
- `parse_amount_to_cents(value: str) -> int` parses exact positive cents and rejects values outside BIGINT.
- `BulkPaymentService.create_payment(payer_uuid: UUID, payments: Sequence[PaymentInput]) -> PaymentResult` performs lock/check/update/insert/commit.
- Typed domain errors distinguish invalid request, unknown firm, insufficient funds, balance overflow, transient DB contention, and unexpected database failures.

- [x] Write parser tests covering whole/fractional values, precision, zero, signs, exponent, huge input, and cents boundaries; write PostgreSQL transaction tests for sample balances, duplicate payees, rollback, overflow, and concurrency.
- [x] Run targeted tests and confirm missing parser/service failures.
- [x] Implement exact cents parsing and validation of total/result balances before any write.
- [x] Implement sorted `SELECT ... FOR UPDATE`, aggregate `UPDATE ... FROM (VALUES ...)`, and multi-values payment `INSERT` in a single transaction.
- [x] Add exactly one full retry for confirmed SQLSTATE `40P01` and never replay an ambiguous commit outcome.
- [x] Run all unit and PostgreSQL service tests.

### Task 4: FastAPI request/response contract

**Files:**
- Create: `src/firm_payments/api.py`
- Create: `src/firm_payments/main.py`
- Create: `tests/test_api.py`

**Interfaces:**
- `POST /v1/bulk-payments` accepts strict string amounts and a nonempty bounded list.
- `GET /health` reports process liveness.
- Responses: 201 after commit; 422 with distinct codes for validation, insufficient funds, and unknown firms; 503 for contention; 500 for unexpected failures.

- [x] Write API tests for sample request, validation, unknown payer/payee, insufficient funds, empty batch, self-payment, and 201 response.
- [x] Run tests and confirm endpoint behavior is missing.
- [x] Implement typed Pydantic schemas, dependency wiring, route, and safe exception mapping.
- [x] Run API tests against PostgreSQL.

### Task 5: Docker Compose, smoke checks, and README

**Files:**
- Create: `Dockerfile`
- Modify: `compose.yaml` to add one-shot migration and API services with health checks
- Create: `.env.example`
- Create: `sample_request.json`
- Create: `scripts/smoke.sh`
- Create: `README.md`
- Modify: `pyproject.toml` for lint/test commands if useful.

**Interfaces:**
- Compose starts PostgreSQL, runs the one-shot migration service, and starts the API with health checks and configurable environment settings.
- Smoke script starts the local stack, seeds demo firms, verifies health and the expected sample payment response, then cleans its temporary resources.
- README documents setup/run/sample requests, configuration, concurrency/transaction design, errors, assumptions, checks, trade-offs, time spent, and pride selection.

- [x] Write smoke assertions for health and sample payment response before implementing the script.
- [x] Run the smoke test and confirm the stack is unavailable.
- [x] Implement Dockerfile, Compose, smoke script, sample request, and challenge-compliant README.
- [x] Run Ruff, pytest against PostgreSQL, Docker Compose smoke script, and inspect final diff/status without staging or committing.
