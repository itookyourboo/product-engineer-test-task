# Firm Payments

Small FastAPI service for atomic bulk transfers between firms' internal USD balances. It implements the TaxDome technical challenge using PostgreSQL as the shared concurrency coordinator for all application instances.

## Design

- Amounts arrive as positive decimal strings and are parsed directly to integer cents. No floating-point money arithmetic is used.
- PostgreSQL stores balances and payments as signed `BIGINT` cents. The service validates the request total and every resulting balance against the nonnegative BIGINT range before making writes; database constraints provide a second line of defense.
- Each request runs in one `READ COMMITTED` transaction. It locks the payer and all unique payees with `SELECT ... FOR UPDATE`, ordered by immutable firm ID, checks the payer's opening balance against the gross outgoing total, updates one aggregated balance delta per firm, and inserts one payment row per input entry.
- Repeated payees are supported. Their balance credit is aggregated while the individual payment amounts and descriptions remain separate rows.
- The transaction commits before the API returns `201`. A payment insert or database failure rolls back the balance updates.
- Only a confirmed PostgreSQL deadlock (`40P01`) retries the whole transaction, once. Lock/statement timeout, pool saturation, other database failures, and ambiguous commit outcomes are not replayed.

## API

`POST /v1/bulk-payments`

- `201 Created`: `{"payment_count": 3, "total_amount": "13251.25"}`
- `422`: request validation, insufficient funds, or unknown firm. The response has a machine-readable `detail.code`, including `invalid_request`, `insufficient_funds`, `firm_not_found`, `amount_out_of_range`, and `balance_out_of_range`.
- `500`: unexpected database integrity, schema, or programming errors; details are not exposed.
- `503`: database contention or unavailability. `outcome_unknown` means the connection failed during commit and callers must not automatically replay the request.
- `amount` is a positive decimal string with at most two fractional digits. Leading zeroes are accepted. Its text is limited to 20 characters, including the decimal point; this input-length limit is separate from the positive BIGINT cents range of 1 through 9,223,372,036,854,775,807.

The batch limit caps the number of accepted payment items, but request JSON is parsed before that check. This service does not set an HTTP body-byte limit or a description-length limit; configure those limits at the ingress proxy for a public deployment.

`GET /health` reports process liveness. It does not check database readiness.

The endpoint rejects empty batches and payer-to-self payments. The default configurable batch limit is 1,000 payments. Authentication, authorization, idempotency, external payment rails, and multi-currency are out of scope.

## Run with Docker Compose

Docker Compose starts PostgreSQL, runs a one-shot Alembic migration service, then starts the API. Keeping migrations separate means API replicas do not race to migrate the schema. The default host ports are PostgreSQL `5433` and API `18080`; both can be changed through `.env`.

```bash
cp .env.example .env
docker compose up --build --wait
docker compose exec api python -m firm_payments.seed
curl -sS -X POST http://localhost:18080/v1/bulk-payments \
  -H 'Content-Type: application/json' \
  --data-binary @sample_request.json
```

The sample seed inserts the three firms from the challenge and is safe to run more than once. It does not reset balances or delete payment history. To reset this **local Compose database**, run `docker compose down --volumes` and then start it again. That removes this project's local database volume.

## Run locally

Python 3.12 or newer, `uv`, and Docker are required. The default database URL expects the Compose PostgreSQL service on `localhost:5433`.

```bash
cp .env.example .env
uv sync --extra dev
docker compose up -d db
uv run alembic upgrade head
uv run python -m firm_payments.seed
uv run uvicorn firm_payments.main:app --reload
```

Use the same `curl` request above. To stop the local database, run `docker compose down` (without `--volumes` to keep its data).

## Tests and checks

The integration and concurrency tests require the Compose PostgreSQL database and an applied migration:

```bash
docker compose up -d db
uv run alembic upgrade head
uv run pytest
uv run ruff check src tests alembic
```

The suite covers exact money parsing and a successful maximum BIGINT transfer, migrated database constraints, API contracts, rollback after insert failure and cancellation, repeated recipients, deterministic PostgreSQL lock contention across separate engine pools, shared-recipient concurrent credits, opposite-direction transfers with no deadlock retry, lock timeout, pool exhaustion, and ambiguous-commit non-retry.

The repeatable end-to-end smoke check builds an isolated Compose project, seeds the sample firms, calls the health and payment endpoints, and removes only its own temporary database volume on exit:

```bash
./scripts/smoke.sh
```

## Configuration

All application settings use the `FIRM_PAYMENTS_` prefix. `.env.example` lists the defaults for:

- `FIRM_PAYMENTS_DATABASE_URL`
- `FIRM_PAYMENTS_BATCH_LIMIT`
- `FIRM_PAYMENTS_POOL_SIZE`, `FIRM_PAYMENTS_MAX_OVERFLOW`, and `FIRM_PAYMENTS_POOL_TIMEOUT_SECONDS`
- `FIRM_PAYMENTS_LOCK_TIMEOUT_MS` and `FIRM_PAYMENTS_STATEMENT_TIMEOUT_MS`

`lock_timeout_ms` must be lower than `statement_timeout_ms`. Pool wait is bounded separately from database lock and statement waits. Each application worker has its own SQLAlchemy pool, so size the per-process pool with the PostgreSQL connection limit in mind.

## Assumptions and trade-offs

- The payer must have enough opening balance for the gross outgoing amount; same-request credits do not fund its payments.
- All transfers are USD and there are no fees, holds, refunds, or external payment side effects.
- Firm balances are nonnegative. A payment must not make any affected balance exceed signed BIGINT capacity.
- `READ COMMITTED` plus explicit participant row locks is preferred here over SERIALIZABLE isolation or optimistic version columns. Locks are taken in stable firm-ID order to avoid common cycles between concurrent transfers. Other database code must follow the same lock order; deadlock retry remains as a safety net.
- PostgreSQL and psycopg are required for meaningful concurrency tests; SQLite is not used as a substitute.
- A client timeout or task cancellation while commit is in flight can leave the outcome unknown. Since idempotency is explicitly out of scope, the service does not retry such outcomes.

## Issues encountered

- The local machine already had PostgreSQL bound to port 5432, so the Compose host port defaults to 5433 and is configurable.
- SQLAlchemy's asyncio support requires its `asyncio` extra; the dependency is declared as `sqlalchemy[asyncio]` so `greenlet` is installed.
- Mutation checks exposed why the row lock and stable lock order matter. Removing `FOR UPDATE` made the concurrent overspend scenario unsafe. Changing from firm-ID order to payer-first made the deterministic opposite-direction test observe both service requests blocked by the external holder, instead of the second request waiting behind the first request's shared low-ID lock. This reproduced the lock-ordering regression the test is designed to catch.
- Moving the balance update into a committed transaction before inserting payment rows made the insert-failure rollback check fail. Removing recipient-delta aggregation also broke the repeated and shared-recipient balance assertions. The mutations were reverted before the final test run.

## Possible improvements

- Authenticate callers and authorize each payer firm.
- Add idempotency keys and persist request outcomes so clients can safely retry after network failures.
- Replace the mutable balance as the accounting source of truth with an append-only, reconcilable ledger.
- Add a readiness endpoint, structured operational metrics, tracing, audit retention, and explicit request-size limits.
- Add reversal/refund workflows if the business needs corrections after a committed transfer.

## AI use

OpenAI Codex was used for specification analysis, design discussion, implementation, and test authoring. Before submission, export this Codex conversation **without editing or summarizing it** and include the transcript with the repository; this workspace does not expose a raw conversation-export file, so no reconstructed transcript is presented as an original log.

## Candidate reflection

- Time spent: **fill in before submission** (`<3h`, `3h to 6h`, or `>6h` with duration).
- Pride in the work: **fill in before submission** (`Very proud`, `Fairly proud`, `Good enough`, or `Somewhat disappointed`).
