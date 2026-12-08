# Codex conversation

## User

Review the uncommitted idempotency implementation against the existing payment service.

Focus on concurrent key claims, transaction rollback, ambiguous commits, request fingerprinting and interactions with firm lock ordering.

Check whether any execution scenario could result in duplicate payments, incorrect replays or new deadlocks.

Also check backward compatibility and whether the tests actually verify the intended guarantees.

Report concrete defects and unnecessary complexity. Don't modify anything or suggest unrelated production features.

## Assistant

I’ll inspect the uncommitted diff alongside the existing payment flow and its tests, focusing on the failure and lock-order scenarios you listed. I’ll keep this read-only.

## Assistant

I’ve loaded the required workflow guidance and confirmed the working tree has changes to the API, payment service, schema, migration, and tests. I’m now tracing how those changes fit the existing database transaction and firm-lock behavior.

## Assistant

The claim protocol is a PostgreSQL `INSERT ... ON CONFLICT DO NOTHING` followed by a fresh `SELECT`; at `READ COMMITTED`, that should make a same-key waiter see the winner after it commits, or take ownership if it rolls back. I’m checking the transaction error paths and what the tests actually synchronize/assert next.

## Assistant

The concurrency and rollback tests use separate PostgreSQL engines and assert only one set of financial writes; the replay test also proves it avoids firm locks and current balance checks. One coverage gap is emerging: the commit ambiguity tests exercise the unkeyed path or simulate a lost response after a normal commit, rather than exercising the keyed service’s `outcome_unknown` path with a later same-key retry.

## Assistant

I’m checking one edge of the commit error classification: PostgreSQL can distinguish an explicit server rejection from a connection failure, and only the latter should be treated as an unknown outcome. I’m verifying whether the implementation’s SQLSTATE handling covers the relevant commit errors.

## Assistant

## Findings

I found **no execution path in the implementation that appears to duplicate a payment or create a new deadlock**. The idempotency claim and financial writes share one transaction; the claim happens before the existing firm locks, which remain ordered by firm ID. At the configured `READ COMMITTED` isolation level, a same-key waiter either sees the committed outcome or can claim the key after the first transaction rolls back. I reviewed the tests but did not run them.

- **Coverage gap — keyed ambiguous commit recovery:** [`test_ambiguous_commit_outcome_is_not_retried`]( ./tests/test_payments.py:457) uses a fake engine and an unkeyed request. [`test_committed_payment_is_replayed_after_lost_response`]( ./tests/test_payments.py:1021) raises after a normal commit returns. Together they cover parts of the behavior, but neither exercises a keyed request whose commit raises `outcome_unknown`, followed by a retry with the same key.

- **Coverage gap — fingerprint contents:** [`test_idempotency_key_replays_and_rejects_changed_payload`]( ./tests/test_api.py:71) checks equivalent amount formatting and a changed amount. The fingerprint code also includes payee, description, and list order ([`payments.py`]( ./src/firm_payments/payments.py:342)), but the tests would not catch a regression that stopped distinguishing those fields.

- **Documentation conflict:** The implementation and README describe idempotency, while the added design and plan still list it as out of scope ([design]( ./docs/superpowers/specs/2026-12-08-firm-payments-design.md:5), [plan]( ./docs/superpowers/plans/2026-12-08-firm-payments.md:25)).

- **Unnecessary stored metadata:** `created_at` is added to the outcome table ([`tables.py`]( ./src/firm_payments/tables.py:67)) but is never read; the README says records are retained indefinitely. It currently adds storage without serving an implemented behavior.

## User

Good findings. Let's address the remaining gaps.

- Test keyed ambiguous commit recovery for both outcomes: the transaction committed and the transaction did not commit. A retry with the same key must result in exactly one successful transfer. Simulate the failure at the commit boundary rather than after a normal service return.
- Parameterize fingerprint tests to cover changes in payee, description and payment order.
- Update the design and plan to reflect why we reconsidered idempotency, preserving the original decision history.

Keep created_at for diagnostics and potential retention policies. I don't consider it unnecessary complexity.

Run the full suite. Don't introduce new features or unrelated refactoring.

## Assistant

I’ll add the commit-boundary regression cases first, then extend the fingerprint coverage and reconcile the design/plan history. I’ll keep `created_at`, make no production changes, and run the full suite as requested.

## Assistant

The new regressions now hit the real PostgreSQL transaction path and force a failure exactly at `commit()`: one case commits before losing the acknowledgment, the other rolls back before reporting the same unknown outcome. The fingerprint cases vary amount, payee, description, and order while also checking UUID and decimal normalization on replay. I’m running those focused tests before updating the historical docs.

## Assistant

The first focused run was blocked before reaching the tests: sandbox network policy denied connections to the configured PostgreSQL service at `localhost:5433`. Since these integration tests require that database, I’m requesting an approved run with local database access, then I’ll proceed to the full suite.

## Assistant

The focused integration tests pass: 6 passed, including both commit-boundary outcomes and all fingerprint mutations. I also updated the plan/spec to record that idempotency was initially excluded and later added to make unknown-commit retries safe. I’m running the full suite now.

## Assistant

Added the requested regression coverage and documentation updates. No production code changed, and `created_at` remains in place.

- Added commit-boundary tests for both a committed transaction with a lost acknowledgment and a rolled-back transaction. Retrying with the same key leaves exactly one transfer.
- Parameterized fingerprint checks for amount, payee, description, and payment order; equivalent decimal amounts and uppercase UUIDs replay successfully.
- Updated the design and plan to explain the original exclusion and why idempotency was later added. Updated the README’s coverage summary.

**Verification:** Full suite passed: **77 passed**. Ruff and `git diff --check` passed.
