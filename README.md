# Firm Payments

FastAPI endpoint for atomic bulk transfers between firms' USD balances. PostgreSQL stores balances and payment history; money is represented as integer cents.

## Behavior

- A batch locks the payer and all payees with `SELECT ... FOR UPDATE`, ordered by firm ID. Repeated payees are supported: balance changes are aggregated, while each payment remains a separate row.
- Balance updates, payment inserts, and an optional idempotency outcome share one SQLAlchemy transaction. A successful keyed retry returns the saved result; reusing the key with a different normalized request returns `409`.
- Amounts are positive decimal strings with at most two fractional digits. The service checks total and resulting balances against signed `BIGINT` limits. The default batch limit is 1,000.
- FastAPI validation uses its standard `422` detail list. Payment-rule failures return `422` with a message; changed idempotency requests return `409`. Unexpected errors use FastAPI's standard `500` response.

We deliberately reduced the scope for this single-endpoint assignment. Ordered row locks and PostgreSQL transactions protect the business invariants, so the service does not add deadlock retries, SQLSTATE-specific responses, or custom rollback and connection-release recovery. A failed response does not prove that a transaction rolled back if the connection failed during commit. Do not blindly retry an unkeyed request; use the same idempotency key to safely retry an uncertain request.

## Run with Docker Compose

Compose starts PostgreSQL, runs Alembic migrations, then starts the API. The sample seed command inserts three firms and can be run repeatedly.

```bash
cp .env.example .env
docker compose up --build --wait
docker compose exec api python -m firm_payments.seed
curl -sS -X POST http://localhost:18080/v1/bulk-payments \
  -H 'Content-Type: application/json' \
  --data-binary @sample_request.json
```

PostgreSQL is exposed on port `5433` and the API on `18080` by default. Change these in `.env`. To reset the local database, run `docker compose down --volumes`.

For local development, start the Compose database, then run:

```bash
docker compose up -d db
uv sync --extra dev
uv run alembic upgrade head
uv run python -m firm_payments.seed
uv run uvicorn firm_payments.main:app --reload
```

## Tests and configuration

The tests use PostgreSQL for rollback, balance limits, row locking, shared-recipient credits, opposite-direction transfers, and concurrent idempotency. Start the database and apply migrations before running them:

```bash
docker compose up -d db
uv run alembic upgrade head
uv run pytest
uv run ruff check src tests alembic
```

Settings use the `FIRM_PAYMENTS_` prefix: `DATABASE_URL` and `BATCH_LIMIT`. Database lock and statement timeouts are fixed at 2 and 5 seconds; the connection pool wait is fixed at 5 seconds. PostgreSQL and psycopg are required for concurrency tests; SQLite is not used as a substitute.

## Assignment notes

OpenAI Codex was used for specification analysis, design discussion, implementation, code review, and test authoring. Conversation transcripts are in [`conversations/`](conversations/): `implement.md` covers the requirements, design, and implementation; `simplify.md` records the simplification work; `review_main.md` and `review_idempotency.md` contain code reviews. Tool activity and internal reasoning were omitted, and machine-specific paths and identifiers were redacted.

- Time spent: `3h to 6h` (`4h`).
- Pride in the work: `Good enough`.
