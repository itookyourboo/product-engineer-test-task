from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID, uuid4

import pytest
from psycopg.errors import CheckViolation, DeadlockDetected, UndefinedTable
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction

from firm_payments.db import create_database_engine
from firm_payments.errors import PaymentError
from firm_payments.payments import (
    BulkPaymentService,
    PaymentInput,
    PaymentResult,
    _ConfirmedDeadlock,
    _database_error,
    _is_confirmed_deadlock,
    parse_amount_to_cents,
)
from firm_payments.settings import Settings
from firm_payments.tables import firms, payments


def make_payment_inputs(
    payments_to_make: Sequence[tuple[str, UUID, str]],
) -> list[PaymentInput]:
    return [
        PaymentInput(
            amount_cents=parse_amount_to_cents(amount),
            payee_firm_uuid=payee_uuid,
            description=description,
        )
        for amount, payee_uuid, description in payments_to_make
    ]


async def read_balance(db_engine: AsyncEngine, firm_uuid: UUID) -> int:
    async with db_engine.connect() as connection:
        balance = await connection.scalar(
            select(firms.c.balance_cents).where(firms.c.uuid == str(firm_uuid))
        )
    assert balance is not None
    return int(balance)


async def read_payment_count(db_engine: AsyncEngine, payer_uuid: UUID) -> int:
    async with db_engine.connect() as connection:
        count = await connection.scalar(
            select(func.count())
            .select_from(payments)
            .join(firms, payments.c.payer_firm_id == firms.c.id)
            .where(firms.c.uuid == str(payer_uuid))
        )
    assert count is not None
    return int(count)


def make_test_engine(
    db_engine: AsyncEngine,
    *,
    pool_size: int = 1,
    max_overflow: int = 0,
    pool_timeout_seconds: float = 1,
    lock_timeout_ms: int = 10_000,
    statement_timeout_ms: int = 12_000,
) -> AsyncEngine:
    settings = Settings(
        _env_file=None,
        database_url=db_engine.url.render_as_string(hide_password=False),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout_seconds=pool_timeout_seconds,
        lock_timeout_ms=lock_timeout_ms,
        statement_timeout_ms=statement_timeout_ms,
    )
    return create_database_engine(settings)


async def wait_for_payment_lock_waiters(
    db_engine: AsyncEngine,
    count: int,
    timeout_seconds: float = 2,
) -> dict[int, list[int]]:
    query = text(
        "SELECT pid, pg_blocking_pids(pid) AS blockers, query AS current_query "
        "FROM pg_stat_activity "
        "WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() "
        "AND wait_event_type = 'Lock'"
    )
    last_rows = []
    try:
        async with db_engine.connect() as connection:
            async with asyncio.timeout(timeout_seconds):
                while True:
                    await connection.execute(text("SELECT pg_stat_clear_snapshot()"))
                    last_rows = (await connection.execute(query)).mappings().all()
                    if len(last_rows) >= count:
                        return {
                            int(row["pid"]): [int(blocker) for blocker in row["blockers"]]
                            for row in last_rows
                        }
                    await asyncio.sleep(0.01)
    except TimeoutError as error:
        async with db_engine.connect() as connection:
            activity = (
                await connection.execute(
                    text(
                        "SELECT pid, state, wait_event_type, wait_event, query "
                        "FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid()"
                    )
                )
            ).mappings().all()
        raise AssertionError(
            f"Expected {count} PostgreSQL lock waiters; observed {last_rows!r}; "
            f"activity: {activity!r}"
        ) from error


async def wait_for_cancel_test_insert(
    db_engine: AsyncEngine,
    timeout_seconds: float = 2,
) -> None:
    query = text(
        "SELECT 1 FROM pg_stat_activity "
        "WHERE datname = current_database() "
        "AND pid <> pg_backend_pid() "
        "AND wait_event = 'PgSleep'"
    )
    async with db_engine.connect() as connection:
        async with asyncio.timeout(timeout_seconds):
            while True:
                await connection.execute(text("SELECT pg_stat_clear_snapshot()"))
                if await connection.scalar(query) is not None:
                    return
                await asyncio.sleep(0.01)


def watch_deadlock_retries(
    service: BulkPaymentService,
    monkeypatch: pytest.MonkeyPatch,
) -> list[int]:
    retries = [0]
    create_once = service._create_payment_once

    async def count_retries(
        payer_uuid: UUID,
        payment_inputs: Sequence[PaymentInput],
        total_amount_cents: int,
        idempotency_key: str | None,
        request_hash: bytes | None,
    ) -> PaymentResult:
        try:
            return await create_once(
                payer_uuid,
                payment_inputs,
                total_amount_cents,
                idempotency_key,
                request_hash,
            )
        except _ConfirmedDeadlock:
            retries[0] += 1
            raise

    monkeypatch.setattr(service, "_create_payment_once", count_retries)
    return retries


async def test_sample_transfer_preserves_duplicate_payments_and_balances(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(5_000_000)
    lopez_uuid = await firm_factory(50_000)
    nair_uuid = await firm_factory(200_000)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs(
        [
            ("6250", nair_uuid, "Overflow returns, August 2026"),
            ("5800.5", nair_uuid, "Amended returns, August 2026"),
            ("1200.75", lopez_uuid, "Bookkeeping cleanup, 3 clients"),
        ]
    )

    result = await service.create_payment(payer_uuid, items)

    assert result.payment_count == 3
    assert result.total_amount_cents == 1_325_125
    assert await read_balance(db_engine, payer_uuid) == 3_674_875
    assert await read_balance(db_engine, lopez_uuid) == 170_075
    assert await read_balance(db_engine, nair_uuid) == 1_405_050
    assert await read_payment_count(db_engine, payer_uuid) == 3


async def test_insufficient_funds_roll_back_all_writes(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("10.01", payee_uuid, "Too much")])

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.code == "insufficient_funds"
    assert await read_balance(db_engine, payer_uuid) == 1_000
    assert await read_balance(db_engine, payee_uuid) == 0
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_unknown_firm_returns_distinct_error_without_writes(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    unknown_uuid = uuid4()
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("1", unknown_uuid, "Unknown")])

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.code == "firm_not_found"
    assert await read_balance(db_engine, payer_uuid) == 1_000
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_empty_batch_and_self_payment_are_rejected(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    service = BulkPaymentService(db_engine, batch_limit=1000)

    with pytest.raises(PaymentError) as empty_error:
        await service.create_payment(payer_uuid, [])
    self_payment = make_payment_inputs([("1", payer_uuid, "Self")])
    with pytest.raises(PaymentError) as self_error:
        await service.create_payment(payer_uuid, self_payment)

    assert empty_error.value.code == "invalid_request"
    assert self_error.value.code == "invalid_request"
    assert await read_balance(db_engine, payer_uuid) == 1_000
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_batch_limit_is_enforced(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1)
    items = make_payment_inputs(
        [("1", payee_uuid, "One"), ("1", payee_uuid, "Two")]
    )

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.code == "invalid_request"
    assert await read_balance(db_engine, payer_uuid) == 1_000
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_recipient_balance_overflow_is_rejected_before_writes(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(100)
    payee_uuid = await firm_factory(9_223_372_036_854_775_757)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("0.51", payee_uuid, "Overflow")])

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.code == "balance_out_of_range"
    assert await read_balance(db_engine, payer_uuid) == 100
    assert await read_balance(db_engine, payee_uuid) == 9_223_372_036_854_775_757
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_total_amount_overflow_is_rejected_before_writes(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(9_223_372_036_854_775_807)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = [
        PaymentInput(9_223_372_036_854_775_807, payee_uuid, "First"),
        PaymentInput(1, payee_uuid, "Second"),
    ]

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.code == "amount_out_of_range"
    assert await read_balance(db_engine, payer_uuid) == 9_223_372_036_854_775_807
    assert await read_payment_count(db_engine, payer_uuid) == 0


async def test_successful_max_bigint_transfer_uses_full_range(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    max_bigint = 9_223_372_036_854_775_807
    payer_uuid = await firm_factory(max_bigint)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)

    result = await service.create_payment(
        payer_uuid,
        [PaymentInput(max_bigint, payee_uuid, "Maximum representable transfer")],
    )

    assert result == PaymentResult(1, max_bigint)
    assert await read_balance(db_engine, payer_uuid) == 0
    assert await read_balance(db_engine, payee_uuid) == max_bigint
    async with db_engine.connect() as connection:
        stored_amount = await connection.scalar(
            select(payments.c.amount_cents)
            .join(firms, payments.c.payer_firm_id == firms.c.id)
            .where(firms.c.uuid == str(payer_uuid))
        )
    assert stored_amount == max_bigint


async def test_payment_insert_failure_rolls_back_balance_updates(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("1", payee_uuid, "forced test failure")])
    async with db_engine.begin() as connection:
        await connection.exec_driver_sql(
            "ALTER TABLE payments ADD CONSTRAINT ck_test_fail_insert "
            "CHECK (description <> 'forced test failure')"
        )

    try:
        with pytest.raises(PaymentError) as error:
            await service.create_payment(payer_uuid, items)

        assert error.value.status_code == 500
        assert error.value.code == "internal_error"
        assert await read_balance(db_engine, payer_uuid) == 1_000
        assert await read_balance(db_engine, payee_uuid) == 0
        assert await read_payment_count(db_engine, payer_uuid) == 0
    finally:
        async with db_engine.begin() as connection:
            await connection.exec_driver_sql(
                "ALTER TABLE payments DROP CONSTRAINT ck_test_fail_insert"
            )


async def test_confirmed_deadlock_retries_the_whole_transaction_once(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    payment_inputs = make_payment_inputs([("1", payee_uuid, "Retry")])
    apply_payment = service._apply_payment
    attempts = 0

    async def fail_once(
        connection: AsyncConnection,
        payer: UUID,
        items: Sequence[PaymentInput],
        total: int,
    ) -> PaymentResult:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise DBAPIError("UPDATE", {}, DeadlockDetected("deadlock"))
        return await apply_payment(connection, payer, items, total)

    monkeypatch.setattr(service, "_apply_payment", fail_once)

    result = await service.create_payment(payer_uuid, payment_inputs)

    assert result == PaymentResult(1, 100)
    assert attempts == 2
    assert await read_balance(db_engine, payer_uuid) == 900
    assert await read_balance(db_engine, payee_uuid) == 100
    assert await read_payment_count(db_engine, payer_uuid) == 1


def test_only_postgresql_deadlock_sqlstate_is_retryable() -> None:
    deadlock = DBAPIError("UPDATE", {}, DeadlockDetected("deadlock"))
    ambiguous_connection_error = DBAPIError(
        "COMMIT",
        {},
        ConnectionError("connection closed during commit"),
        connection_invalidated=True,
    )

    assert _is_confirmed_deadlock(deadlock)
    assert not _is_confirmed_deadlock(ambiguous_connection_error)


def test_known_integrity_failure_is_internal_error_not_retryable_503() -> None:
    error = DBAPIError("INSERT", {}, CheckViolation("constraint rejected row"))

    mapped = _database_error(error)

    assert mapped.status_code == 500
    assert mapped.code == "internal_error"


def test_schema_error_is_internal_error_not_retryable_503() -> None:
    error = DBAPIError("SELECT", {}, UndefinedTable("table is missing"))

    mapped = _database_error(error)

    assert mapped.status_code == 500
    assert mapped.code == "internal_error"


def test_server_rejection_during_commit_is_not_ambiguous() -> None:
    error = DBAPIError("COMMIT", {}, CheckViolation("deferred constraint rejected commit"))

    mapped = _database_error(error, commit_phase=True)

    assert mapped.status_code == 500
    assert mapped.code == "internal_error"


def test_connection_loss_during_commit_is_ambiguous() -> None:
    error = DBAPIError(
        "COMMIT",
        {},
        ConnectionError("connection closed during commit"),
        connection_invalidated=True,
    )

    mapped = _database_error(error, commit_phase=True)

    assert mapped.status_code == 503
    assert mapped.code == "outcome_unknown"


async def test_ambiguous_commit_outcome_is_not_retried(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CommitFailure:
        async def commit(self) -> None:
            raise DBAPIError(
                "COMMIT",
                {},
                ConnectionError("connection closed during commit"),
                connection_invalidated=True,
            )

        async def rollback(self) -> None:
            return None

    class Connection:
        async def __aenter__(self) -> Connection:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def begin(self) -> CommitFailure:
            return CommitFailure()

    class Engine:
        def connect(self) -> Connection:
            return Connection()

    service = BulkPaymentService(Engine(), batch_limit=1000)  # type: ignore[arg-type]
    payer_uuid = uuid4()
    payment_inputs = make_payment_inputs([("1", uuid4(), "No retry")])
    payment_attempts = 0

    async def unknown_outcome(
        connection: object,
        payer: UUID,
        items: Sequence[PaymentInput],
        total: int,
    ) -> PaymentResult:
        nonlocal payment_attempts
        payment_attempts += 1
        return PaymentResult(len(items), total)

    monkeypatch.setattr(service, "_apply_payment", unknown_outcome)

    with pytest.raises(PaymentError) as error:
        await service.create_payment(payer_uuid, payment_inputs)

    assert error.value.code == "outcome_unknown"
    assert payment_attempts == 1


@pytest.mark.parametrize("commit_reached_database", [False, True], ids=["rolled-back", "committed"])
async def test_keyed_ambiguous_commit_retry_is_exactly_once(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
    commit_reached_database: bool,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    payment_inputs = make_payment_inputs([("2.50", payee_uuid, "Ambiguous commit")])
    idempotency_key = "ambiguous-commit-retry"
    original_commit = AsyncTransaction.commit
    original_rollback = AsyncTransaction.rollback
    commit_attempts = 0

    async def lose_commit_acknowledgment(transaction: AsyncTransaction) -> None:
        nonlocal commit_attempts
        commit_attempts += 1
        if commit_reached_database:
            await original_commit(transaction)
        else:
            await original_rollback(transaction)
        raise DBAPIError(
            "COMMIT",
            {},
            ConnectionError("connection closed at the commit boundary"),
            connection_invalidated=True,
        )

    monkeypatch.setattr(AsyncTransaction, "commit", lose_commit_acknowledgment)
    with pytest.raises(PaymentError) as error:
        await service.create_payment(
            payer_uuid,
            payment_inputs,
            idempotency_key=idempotency_key,
        )

    assert error.value.code == "outcome_unknown"
    assert commit_attempts == 1
    if commit_reached_database:
        assert await read_balance(db_engine, payer_uuid) == 750
        assert await read_balance(db_engine, payee_uuid) == 250
        assert await read_payment_count(db_engine, payer_uuid) == 1
    else:
        assert await read_balance(db_engine, payer_uuid) == 1_000
        assert await read_balance(db_engine, payee_uuid) == 0
        assert await read_payment_count(db_engine, payer_uuid) == 0

    monkeypatch.setattr(AsyncTransaction, "commit", original_commit)
    result = await service.create_payment(
        payer_uuid,
        payment_inputs,
        idempotency_key=idempotency_key,
    )

    assert result == PaymentResult(1, 250)
    assert await read_balance(db_engine, payer_uuid) == 750
    assert await read_balance(db_engine, payee_uuid) == 250
    assert await read_payment_count(db_engine, payer_uuid) == 1


async def test_connection_release_error_after_confirmed_commit_does_not_report_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CommittedTransaction:
        async def commit(self) -> None:
            return None

    class Connection:
        async def __aenter__(self) -> Connection:
            return self

        async def __aexit__(self, *args: object) -> None:
            raise DBAPIError(
                "CLOSE",
                {},
                ConnectionError("connection failed during cleanup"),
                connection_invalidated=True,
            )

        async def begin(self) -> CommittedTransaction:
            return CommittedTransaction()

    class Engine:
        def connect(self) -> Connection:
            return Connection()

    service = BulkPaymentService(Engine(), batch_limit=1000)  # type: ignore[arg-type]
    payer_uuid = uuid4()
    payment_inputs = make_payment_inputs([("1", uuid4(), "Commit confirmed")])
    apply_attempts = 0

    async def committed_payment(
        connection: object,
        payer: UUID,
        items: Sequence[PaymentInput],
        total: int,
    ) -> PaymentResult:
        nonlocal apply_attempts
        apply_attempts += 1
        return PaymentResult(len(items), total)

    monkeypatch.setattr(service, "_apply_payment", committed_payment)

    result = await service.create_payment(payer_uuid, payment_inputs)

    assert result == PaymentResult(1, 100)
    assert apply_attempts == 1


async def test_concurrent_requests_cannot_overspend_one_payer(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(100)
    recipient_a_uuid = await firm_factory(0)
    recipient_b_uuid = await firm_factory(0)
    engine_a = make_test_engine(db_engine)
    engine_b = make_test_engine(db_engine)
    service_a = BulkPaymentService(engine_a, batch_limit=1000)
    service_b = BulkPaymentService(engine_b, batch_limit=1000)
    request_a = make_payment_inputs([("0.80", recipient_a_uuid, "A")])
    request_b = make_payment_inputs([("0.80", recipient_b_uuid, "B")])
    blocker = await db_engine.connect()
    blocker_transaction = await blocker.begin()
    blocker_pid = int(await blocker.scalar(text("SELECT pg_backend_pid()")))
    await blocker.execute(
        select(firms.c.id).where(firms.c.uuid == str(recipient_a_uuid)).with_for_update()
    )
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        tasks.append(asyncio.create_task(service_a.create_payment(payer_uuid, request_a)))
        first_waiter = await wait_for_payment_lock_waiters(db_engine, 1)
        assert len(first_waiter) == 1
        first_pid = next(iter(first_waiter))
        assert first_waiter[first_pid] == [blocker_pid]

        tasks.append(asyncio.create_task(service_b.create_payment(payer_uuid, request_b)))
        waiters = await wait_for_payment_lock_waiters(db_engine, 2)
        assert len(waiters) == 2
        second_pid = next(pid for pid in waiters if pid != first_pid)
        assert first_pid in waiters[second_pid]
        assert len({first_pid, second_pid, blocker_pid}) == 3

        await blocker_transaction.rollback()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=4,
        )

        successes = [result for result in results if isinstance(result, PaymentResult)]
        errors = [result for result in results if isinstance(result, PaymentError)]
        assert len(successes) == 1
        assert len(errors) == 1
        assert errors[0].code == "insufficient_funds"
        assert await read_balance(db_engine, payer_uuid) == 20
        assert await read_payment_count(db_engine, payer_uuid) == 1
    finally:
        if blocker_transaction.is_active:
            await blocker_transaction.rollback()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=4,
            )
        await blocker.close()
        await engine_a.dispose()
        await engine_b.dispose()


async def test_concurrent_opposite_direction_transfers_are_safe(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firm_a_uuid = await firm_factory(1_000)
    firm_b_uuid = await firm_factory(1_000)
    engine_a = make_test_engine(db_engine)
    engine_b = make_test_engine(db_engine)
    service_a = BulkPaymentService(engine_a, batch_limit=1000)
    service_b = BulkPaymentService(engine_b, batch_limit=1000)
    retries_a = watch_deadlock_retries(service_a, monkeypatch)
    retries_b = watch_deadlock_retries(service_b, monkeypatch)
    request_a = make_payment_inputs([("1", firm_b_uuid, "A to B")])
    request_b = make_payment_inputs([("1", firm_a_uuid, "B to A")])
    blocker = await db_engine.connect()
    blocker_transaction = await blocker.begin()
    blocker_pid = int(await blocker.scalar(text("SELECT pg_backend_pid()")))
    await blocker.execute(
        select(firms.c.id).where(firms.c.uuid == str(firm_b_uuid)).with_for_update()
    )
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        # Start the high-ID payer first while its high-ID row is held externally.
        # ID-ordered locking acquires the shared low-ID row first; the next request
        # must then wait behind it rather than taking the high-ID row first.
        tasks.append(asyncio.create_task(service_b.create_payment(firm_b_uuid, request_b)))
        first_waiter = await wait_for_payment_lock_waiters(db_engine, 1)
        assert len(first_waiter) == 1
        first_pid = next(iter(first_waiter))
        assert first_waiter[first_pid] == [blocker_pid]

        tasks.append(asyncio.create_task(service_a.create_payment(firm_a_uuid, request_a)))
        waiters = await wait_for_payment_lock_waiters(db_engine, 2)
        assert len(waiters) == 2
        second_pid = next(pid for pid in waiters if pid != first_pid)
        assert first_pid in waiters[second_pid]
        assert len({first_pid, second_pid, blocker_pid}) == 3

        await blocker_transaction.rollback()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=4,
        )

        assert all(isinstance(result, PaymentResult) for result in results)
        assert retries_a == [0]
        assert retries_b == [0]
        assert await read_balance(db_engine, firm_a_uuid) == 1_000
        assert await read_balance(db_engine, firm_b_uuid) == 1_000
        assert await read_payment_count(db_engine, firm_a_uuid) == 1
        assert await read_payment_count(db_engine, firm_b_uuid) == 1
    finally:
        if blocker_transaction.is_active:
            await blocker_transaction.rollback()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=4,
            )
        await blocker.close()
        await engine_a.dispose()
        await engine_b.dispose()


async def test_partially_overlapping_bulk_batches_credit_shared_recipient(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_a_uuid = await firm_factory(10_000)
    payer_b_uuid = await firm_factory(8_000)
    shared_payee_uuid = await firm_factory(5_000)
    unique_payee_a_uuid = await firm_factory(0)
    unique_payee_b_uuid = await firm_factory(0)
    engine_a = make_test_engine(db_engine)
    engine_b = make_test_engine(db_engine)
    service_a = BulkPaymentService(engine_a, batch_limit=1000)
    service_b = BulkPaymentService(engine_b, batch_limit=1000)
    request_a = make_payment_inputs(
        [
            ("10", shared_payee_uuid, "A shared one"),
            ("15", shared_payee_uuid, "A shared two"),
            ("20", unique_payee_a_uuid, "A unique"),
        ]
    )
    request_b = make_payment_inputs(
        [
            ("30", shared_payee_uuid, "B shared"),
            ("5", unique_payee_b_uuid, "B unique"),
        ]
    )
    blocker = await db_engine.connect()
    blocker_transaction = await blocker.begin()
    blocker_pid = int(await blocker.scalar(text("SELECT pg_backend_pid()")))
    await blocker.execute(
        select(firms.c.id).where(firms.c.uuid == str(shared_payee_uuid)).with_for_update()
    )
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        tasks.append(asyncio.create_task(service_a.create_payment(payer_a_uuid, request_a)))
        tasks.append(asyncio.create_task(service_b.create_payment(payer_b_uuid, request_b)))
        waiters = await wait_for_payment_lock_waiters(db_engine, 2)
        assert len(waiters) == 2
        assert blocker_pid not in waiters
        assert len(set(waiters) | {blocker_pid}) == 3
        assert any(blocker_pid in blockers for blockers in waiters.values())
        assert all(
            set(blockers) <= set(waiters) | {blocker_pid}
            for blockers in waiters.values()
        )

        await blocker_transaction.rollback()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=4,
        )

        assert results == [PaymentResult(3, 4_500), PaymentResult(2, 3_500)]
        assert await read_balance(db_engine, payer_a_uuid) == 5_500
        assert await read_balance(db_engine, payer_b_uuid) == 4_500
        assert await read_balance(db_engine, shared_payee_uuid) == 10_500
        assert await read_balance(db_engine, unique_payee_a_uuid) == 2_000
        assert await read_balance(db_engine, unique_payee_b_uuid) == 500
        assert await read_payment_count(db_engine, payer_a_uuid) == 3
        assert await read_payment_count(db_engine, payer_b_uuid) == 2
    finally:
        if blocker_transaction.is_active:
            await blocker_transaction.rollback()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=4,
            )
        await blocker.close()
        await engine_a.dispose()
        await engine_b.dispose()


async def test_lock_timeout_returns_busy_rolls_back_and_reuses_connection(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service_engine = make_test_engine(
        db_engine,
        pool_timeout_seconds=1,
        lock_timeout_ms=100,
        statement_timeout_ms=1_000,
    )
    service = BulkPaymentService(service_engine, batch_limit=1000)
    blocker = await db_engine.connect()
    blocker_transaction = await blocker.begin()
    await blocker.execute(
        select(firms.c.id).where(firms.c.uuid == str(payer_uuid)).with_for_update()
    )

    try:
        with pytest.raises(PaymentError) as error:
            await asyncio.wait_for(
                service.create_payment(
                    payer_uuid,
                    make_payment_inputs([("1", payee_uuid, "Lock timeout")]),
                ),
                timeout=2,
            )

        assert error.value.status_code == 503
        assert error.value.code == "database_busy"
    finally:
        if blocker_transaction.is_active:
            await blocker_transaction.rollback()
        await blocker.close()

    try:
        async with service_engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
        assert await read_balance(db_engine, payer_uuid) == 1_000
        assert await read_balance(db_engine, payee_uuid) == 0
        assert await read_payment_count(db_engine, payer_uuid) == 0
    finally:
        await service_engine.dispose()


async def test_pool_exhaustion_returns_busy_and_reuses_connection(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service_engine = make_test_engine(
        db_engine,
        pool_size=1,
        max_overflow=0,
        pool_timeout_seconds=0.1,
        lock_timeout_ms=500,
        statement_timeout_ms=1_500,
    )
    service = BulkPaymentService(service_engine, batch_limit=1000)

    try:
        async with service_engine.connect():
            with pytest.raises(PaymentError) as error:
                await asyncio.wait_for(
                    service.create_payment(
                        payer_uuid,
                        make_payment_inputs([("1", payee_uuid, "Pool timeout")]),
                    ),
                    timeout=1,
                )

        assert error.value.status_code == 503
        assert error.value.code == "database_busy"
        async with service_engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
        assert await read_balance(db_engine, payer_uuid) == 1_000
        assert await read_payment_count(db_engine, payer_uuid) == 0
    finally:
        await service_engine.dispose()


async def test_cancellation_after_balance_update_rolls_back_and_releases_connection(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service_engine = make_test_engine(
        db_engine,
        pool_size=1,
        max_overflow=0,
        lock_timeout_ms=1_000,
        statement_timeout_ms=15_000,
    )
    service = BulkPaymentService(service_engine, batch_limit=1000)
    async with db_engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE OR REPLACE FUNCTION test_delay_payment_insert() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN IF NEW.description = 'wait then cancel' THEN "
            "PERFORM pg_sleep(30); END IF; RETURN NEW; END $$"
        )
        await connection.exec_driver_sql(
            "DROP TRIGGER IF EXISTS test_delay_payment_insert ON payments"
        )
        await connection.exec_driver_sql(
            "CREATE TRIGGER test_delay_payment_insert BEFORE INSERT ON payments "
            "FOR EACH ROW EXECUTE FUNCTION test_delay_payment_insert()"
        )

    task = asyncio.create_task(
        service.create_payment(
            payer_uuid,
            make_payment_inputs([("1", payee_uuid, "wait then cancel")]),
        )
    )
    try:
        await wait_for_cancel_test_insert(db_engine, timeout_seconds=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)

        async with service_engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
        assert await asyncio.wait_for(read_balance(db_engine, payer_uuid), timeout=2) == 1_000
        assert await asyncio.wait_for(read_balance(db_engine, payee_uuid), timeout=2) == 0
        assert await asyncio.wait_for(read_payment_count(db_engine, payer_uuid), timeout=2) == 0
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True),
                timeout=3,
            )
        async with db_engine.begin() as connection:
            await connection.exec_driver_sql(
                "DROP TRIGGER IF EXISTS test_delay_payment_insert ON payments"
            )
            await connection.exec_driver_sql("DROP FUNCTION IF EXISTS test_delay_payment_insert()")
        await service_engine.dispose()


async def test_successful_key_replay_skips_firm_locks_and_balance_check(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(500)
    payee_uuid = await firm_factory(0)
    replay_engine = make_test_engine(db_engine)
    first_service = BulkPaymentService(db_engine, batch_limit=1000)
    replay_service = BulkPaymentService(replay_engine, batch_limit=1000)
    first_items = make_payment_inputs([("3.00", payee_uuid, "Replay")])
    replay_items = make_payment_inputs([("0003.0", payee_uuid, "Replay")])

    try:
        first_result = await first_service.create_payment(
            payer_uuid,
            first_items,
            idempotency_key="replay-without-locking",
        )
        async with db_engine.begin() as connection:
            await connection.execute(
                update(firms)
                .where(firms.c.uuid == str(payer_uuid))
                .values(balance_cents=0)
            )

        blocker = await db_engine.connect()
        blocker_transaction = await blocker.begin()
        await blocker.execute(
            select(firms.c.id).where(firms.c.uuid == str(payer_uuid)).with_for_update()
        )
        try:
            replay_result = await asyncio.wait_for(
                replay_service.create_payment(
                    payer_uuid,
                    replay_items,
                    idempotency_key="replay-without-locking",
                ),
                timeout=2,
            )

            assert replay_result == first_result == PaymentResult(1, 300)
            assert await read_balance(db_engine, payer_uuid) == 0
            assert await read_payment_count(db_engine, payer_uuid) == 1
        finally:
            if blocker_transaction.is_active:
                await blocker_transaction.rollback()
            await blocker.close()
    finally:
        await replay_engine.dispose()


async def test_unkeyed_payment_keeps_three_business_statements(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    statement_types: list[str] = []

    def record_statement(
        _connection: object,
        _cursor: object,
        _statement: str,
        _parameters: object,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        if context.compiled is not None:
            statement_type = type(context.compiled.statement).__name__
            if statement_type in {"Select", "Update", "Insert"}:
                statement_types.append(statement_type)

    event.listen(db_engine.sync_engine, "before_cursor_execute", record_statement)
    try:
        result = await service.create_payment(
            payer_uuid,
            make_payment_inputs([("1", payee_uuid, "No idempotency key")]),
        )
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", record_statement)

    assert result == PaymentResult(1, 100)
    assert statement_types == ["Select", "Update", "Insert"]


async def test_different_keys_and_payers_are_independent(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_a_uuid = await firm_factory(1_000)
    payer_b_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("1", payee_uuid, "Independent")])

    await service.create_payment(payer_a_uuid, items, idempotency_key="shared")
    await service.create_payment(payer_a_uuid, items, idempotency_key="different")
    await service.create_payment(payer_b_uuid, items, idempotency_key="shared")

    assert await read_balance(db_engine, payer_a_uuid) == 800
    assert await read_balance(db_engine, payer_b_uuid) == 900
    assert await read_balance(db_engine, payee_uuid) == 300
    assert await read_payment_count(db_engine, payer_a_uuid) == 2
    assert await read_payment_count(db_engine, payer_b_uuid) == 1


async def test_committed_payment_is_replayed_after_lost_response(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("2.50", payee_uuid, "Lost response")])
    create_payment = service.create_payment
    first_call = True

    async def lose_first_response(
        payer: UUID,
        payment_inputs: Sequence[PaymentInput],
        idempotency_key: str | None = None,
    ) -> PaymentResult:
        nonlocal first_call
        result = await create_payment(payer, payment_inputs, idempotency_key=idempotency_key)
        if first_call:
            first_call = False
            raise TimeoutError("Simulated lost response after commit")
        return result

    monkeypatch.setattr(service, "create_payment", lose_first_response)

    with pytest.raises(TimeoutError, match="lost response"):
        await service.create_payment(
            payer_uuid,
            items,
            idempotency_key="lost-response",
        )
    replay = await service.create_payment(
        payer_uuid,
        items,
        idempotency_key="lost-response",
    )

    assert replay == PaymentResult(1, 250)
    assert await read_balance(db_engine, payer_uuid) == 750
    assert await read_balance(db_engine, payee_uuid) == 250
    assert await read_payment_count(db_engine, payer_uuid) == 1


async def test_same_key_requests_serialize_on_postgres_and_replay_once(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    engine_a = make_test_engine(db_engine)
    engine_b = make_test_engine(db_engine)
    service_a = BulkPaymentService(engine_a, batch_limit=1000)
    service_b = BulkPaymentService(engine_b, batch_limit=1000)
    items = make_payment_inputs([("1", payee_uuid, "Concurrent key")])
    claim_ready = asyncio.Event()
    release_claim = asyncio.Event()
    owner_pid: list[int] = []
    claim = service_a._claim_idempotency_key

    async def pause_after_claim(
        connection: AsyncConnection,
        payer: UUID,
        key: str,
        request_hash: bytes,
        result: PaymentResult,
    ) -> PaymentResult | None:
        replay = await claim(connection, payer, key, request_hash, result)
        if replay is None:
            pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            owner_pid.append(int(pid))
            claim_ready.set()
            await release_claim.wait()
        return replay

    monkeypatch.setattr(service_a, "_claim_idempotency_key", pause_after_claim)
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        tasks.append(
            asyncio.create_task(
                service_a.create_payment(payer_uuid, items, idempotency_key="same-key")
            )
        )
        await asyncio.wait_for(claim_ready.wait(), timeout=2)
        tasks.append(
            asyncio.create_task(
                service_b.create_payment(payer_uuid, items, idempotency_key="same-key")
            )
        )
        waiters = await wait_for_payment_lock_waiters(db_engine, 1)
        assert len(waiters) == 1
        waiter_pid, blockers = next(iter(waiters.items()))
        assert blockers == owner_pid
        assert waiter_pid not in owner_pid

        release_claim.set()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=4,
        )

        assert results == [PaymentResult(1, 100), PaymentResult(1, 100)]
        assert await read_balance(db_engine, payer_uuid) == 900
        assert await read_balance(db_engine, payee_uuid) == 100
        assert await read_payment_count(db_engine, payer_uuid) == 1
    finally:
        release_claim.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        await engine_a.dispose()
        await engine_b.dispose()


async def test_failed_key_owner_rolls_back_and_unblocks_waiting_request(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    engine_a = make_test_engine(db_engine)
    engine_b = make_test_engine(db_engine)
    service_a = BulkPaymentService(engine_a, batch_limit=1000)
    service_b = BulkPaymentService(engine_b, batch_limit=1000)
    first_items = make_payment_inputs([("1", payee_uuid, "First transaction")])
    waiting_items = make_payment_inputs([("2", payee_uuid, "Waiting transaction")])
    apply_payment = service_a._apply_payment
    writes_ready = asyncio.Event()
    release_failure = asyncio.Event()
    owner_pid: list[int] = []

    async def apply_then_fail(
        connection: AsyncConnection,
        payer: UUID,
        payment_inputs: Sequence[PaymentInput],
        total_amount_cents: int,
    ) -> PaymentResult:
        await apply_payment(connection, payer, payment_inputs, total_amount_cents)
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        owner_pid.append(int(pid))
        writes_ready.set()
        await release_failure.wait()
        raise PaymentError(422, "forced_failure", "Force transaction rollback after writes.")

    monkeypatch.setattr(service_a, "_apply_payment", apply_then_fail)
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        tasks.append(
            asyncio.create_task(
                service_a.create_payment(
                    payer_uuid,
                    first_items,
                    idempotency_key="reuse-after-failure",
                )
            )
        )
        await asyncio.wait_for(writes_ready.wait(), timeout=2)
        tasks.append(
            asyncio.create_task(
                service_b.create_payment(
                    payer_uuid,
                    waiting_items,
                    idempotency_key="reuse-after-failure",
                )
            )
        )
        waiters = await wait_for_payment_lock_waiters(db_engine, 1)
        assert len(waiters) == 1
        waiter_pid, blockers = next(iter(waiters.items()))
        assert blockers == owner_pid
        assert waiter_pid not in owner_pid

        release_failure.set()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=4,
        )

        assert isinstance(results[0], PaymentError)
        assert results[0].code == "forced_failure"
        assert results[1] == PaymentResult(1, 200)
        assert await read_balance(db_engine, payer_uuid) == 800
        assert await read_balance(db_engine, payee_uuid) == 200
        assert await read_payment_count(db_engine, payer_uuid) == 1
    finally:
        release_failure.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        await engine_a.dispose()
        await engine_b.dispose()
