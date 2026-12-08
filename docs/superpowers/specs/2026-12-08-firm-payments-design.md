# Firm Payments Service Design

## Intent

Build a small FastAPI service that transfers money between firm balances in one atomic PostgreSQL transaction. It should demonstrate exact money handling, concurrency safety across application instances, and clear failure behavior without adding payment rails or authentication. Optional idempotency keys make client retries safe when the commit result is unknown.

## Decision History

The original challenge scope excluded idempotency to keep the service focused on atomic balance updates, exact money handling, and firm lock ordering. Review of commit failure behavior changed that decision: a connection can fail after PostgreSQL commits but before the API receives confirmation, and an unkeyed retry can then apply the payment twice. The service now accepts an optional payer-scoped `Idempotency-Key` and persists successful outcomes in the same transaction as the payment. Requests without the header retain the original behavior.

## Goals

- Accept a payer and 1–1,000 payment entries per request by default; make the limit configurable.
- Parse positive USD decimal strings exactly to cents.
- Reject unknown firms, empty batches, and payer-to-self payments with HTTP 422 and distinct error codes.
- Ensure the payer can fund the gross total from its locked pre-transaction balance.
- Apply all balance changes and payment rows atomically.
- Handle concurrent overlapping requests through PostgreSQL row locks and deterministic firm ID order.
- Check all amounts and resulting balances against signed BIGINT limits before writing.
- Retry a whole transaction once only when PostgreSQL confirms a deadlock; never retry a commit with ambiguous outcome.
- Allow clients to retry an ambiguous commit with the same optional idempotency key and receive the original successful result.
- Provide migrations, sample data, Docker Compose, smoke tests, and a runnable README.
- Run schema migrations as a one-shot deployment step so horizontally scaled API replicas do not race to migrate on startup.

## Non-goals

- Authentication/authorization, multi-currency, external payment rails, refunds, and production ledger/reconciliation features.
- Async background processing or a distributed lock service.

## Selected Approach

Use Python 3.12+, FastAPI, Pydantic, async SQLAlchemy Core, Psycopg 3, PostgreSQL, Alembic, and pytest. The endpoint uses READ COMMITTED and one explicit transaction. It locks the payer and all unique payees with one `SELECT ... ORDER BY id FOR UPDATE`, validates the locked state in Python, applies aggregated balance deltas in one SQL UPDATE, inserts individual payment rows with one bulk INSERT, and commits before returning 201.

When a key is supplied, the transaction first inserts a provisional outcome row keyed by payer UUID and key. A conflict waits for the in-flight owner; after it commits, the request compares a normalized request fingerprint and either replays the saved result or returns 409. A mismatch does not take firm locks. If the owner rolls back, the waiting request can claim the key. The key row has no firm foreign key so this claim cannot take an implicit firm lock before the ordered participant locks. The key row, balance updates, and payment rows commit or roll back together.

Conditional balance updates and additive credits can also protect individual rows, but payer-first lock ordering can deadlock on opposite-direction transfers. Optimistic version checks require extra schema and retry logic. SERIALIZABLE adds serialization failures and retries without improving this explicit-locking workload enough to justify the extra complexity.

## Business Rules and Assumptions

- Amounts are positive decimal strings with at most two fractional digits, USD only.
- Funding is checked against the payer's opening balance and gross outgoing total; same-request credits do not fund debits.
- Empty batches and self-payments are invalid.
- Duplicate payees are supported; each input payment remains a separate payment row while balance deltas are aggregated by firm.
- Balances never fall below zero. BIGINT overflow is rejected before writes.
- Unknown firms and invalid requests return 422 with distinct machine-readable error codes.
- The `payments` array is limited by the configurable batch limit; each amount string is bounded to the representable BIGINT range.
- Database transaction failures return a retryable service error except that ambiguous commit outcomes are never retried internally.
- A same-key retry after an ambiguous commit is safe whether the original transaction committed or rolled back; the service itself never retries an ambiguous commit.
- Request fingerprints use canonical UUIDs, amounts in cents, exact descriptions, and payment-list order, so equivalent valid decimal strings replay as the same request.
- Successful outcomes are retained indefinitely; deleting one could allow a late retry to repeat a transfer.

## Transaction Flow

1. Validate the body and, when present, the idempotency key and normalized request fingerprint.
2. Begin a transaction at READ COMMITTED. For keyed requests, claim the payer/key outcome row before locking firms; return a matching committed result or 409 on a fingerprint mismatch.
3. Select all unique participating firms by UUID, ordered by immutable internal ID, and lock them `FOR UPDATE`.
4. Check all requested UUIDs exist, payer balance covers gross total, and each resulting balance remains within `0..2^63-1`.
5. Update each firm balance once using an aggregated cents delta and insert one payment row per request entry.
6. Commit; only then return HTTP 201. The keyed outcome row is committed atomically with the financial writes.

Confirmed PostgreSQL deadlock SQLSTATE `40P01` permits exactly one retry of the entire transaction. Pool exhaustion, lock timeout, statement timeout, other database failures, and ambiguous commit results are never automatically replayed.

## API Contract

- `POST /v1/bulk-payments`
- `201`: payment count and total amount as a canonical decimal string.
- `422`: invalid request, insufficient funds, or unknown firm, each with a distinct error code.
- `409`: an idempotency key already belongs to a successful request with a different normalized payload.
- `503`: transient database or connection-pool contention.
- `500`: unexpected internal failure, without exposing database internals.
- `GET /health`: process health only; database readiness is checked through a separate readiness signal if needed.
- The batch count is bounded after JSON parsing. The service does not enforce a body-byte or description-length limit; deployments should configure ingress request-size limits.

## Data Model

- `firms`: BIGINT identity primary key, unique UUID text, name, nonnegative BIGINT balance in cents.
- `payments`: BIGINT identity primary key, payer/payee foreign keys, positive BIGINT amount in cents, description, and a check preventing self-payment.
- `payment_idempotency`: payer UUID and idempotency key primary key, 32-byte request fingerprint, saved payment count and total, and a creation timestamp. It intentionally has no firm foreign key to preserve the claim-before-firm-lock ordering.
- Foreign keys use RESTRICT; firms and payment history are not deleted by the service.

Successful outcome rows are not expired because deleting one would allow a sufficiently late retry to repeat a transfer. `created_at` is retained for diagnostics and possible future retention policies; any policy that deletes rows must account for the duplicate-payment risk.

## Operational Defaults

- Batch limit: 1,000 payments.
- Local PostgreSQL host port: 5433 by default and configurable, because port 5432 is already used by an unrelated local stack.
- Pool size, overflow, pool wait, lock timeout, and statement timeout are configurable.
- `lock_timeout` is lower than `statement_timeout`; pool wait is bounded separately.
- No SQL is executed concurrently within one transaction. Each request owns its connection for the transaction duration.

## Alternatives Considered

- **Payer conditional debit plus atomic recipient increments:** correct per row, but creates payer-first deadlock cycles for A→B/B→A requests and complicates distinguishing unknown firms.
- **Optimistic versioning:** requires version fields and transaction retries for conflicts; unnecessary for this small balance transfer.
- **SERIALIZABLE isolation:** valid, but introduces serialization failures and retry behavior where explicit row locking is easier to explain and test.

## Open Implementation Choices

- Exact environment variable names and initial timeout values, with defaults selected for local development and documented as tunable.
- Demo seed behavior must be safe and clearly limited to the local Compose database.
- Smoke tests should use a real PostgreSQL service, not SQLite, so row-lock behavior is exercised.
