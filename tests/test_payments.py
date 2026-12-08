from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from firm_payments.payments import (
    BulkPaymentService,
    PaymentInput,
    PaymentResult,
)
from firm_payments.tables import firms, payments


def make_payment_inputs(
    payments_to_make: Sequence[tuple[str, UUID, str]],
) -> list[PaymentInput]:
    return [
        PaymentInput(
            amount=amount,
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


@asynccontextmanager
async def hold_firm_lock(db_engine: AsyncEngine, firm_uuid: UUID) -> AsyncIterator[int]:
    async with db_engine.begin() as connection:
        pid = int(await connection.scalar(text("SELECT pg_backend_pid()")))
        await connection.execute(
            select(firms.c.id).where(firms.c.uuid == str(firm_uuid)).with_for_update()
        )
        yield pid


async def cancel_tasks(tasks: list[asyncio.Task[object]]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)


async def wait_for_payment_lock_waiters(
    db_engine: AsyncEngine,
    count: int,
    timeout_seconds: float = 2,
) -> dict[int, list[int]]:
    query = text(
        "SELECT pid, pg_blocking_pids(pid) AS blockers "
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
                (
                    await connection.execute(
                        text(
                            "SELECT pid, state, wait_event_type, wait_event, query "
                            "FROM pg_stat_activity WHERE datname = current_database() "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                )
                .mappings()
                .all()
            )
        raise AssertionError(
            f"Expected {count} PostgreSQL lock waiters; observed {last_rows!r}; "
            f"activity: {activity!r}"
        ) from error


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

    with pytest.raises(HTTPException) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.status_code == 422
    assert error.value.detail == "The payer has insufficient funds."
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

    with pytest.raises(HTTPException) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.status_code == 422
    assert error.value.detail == "One or more firms were not found."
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

    with pytest.raises(HTTPException) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.status_code == 422
    assert error.value.detail == "A resulting firm balance would exceed BIGINT limits."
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
        PaymentInput(
            amount="92233720368547758.07",
            payee_firm_uuid=payee_uuid,
            description="First",
        ),
        PaymentInput(amount="0.01", payee_firm_uuid=payee_uuid, description="Second"),
    ]

    with pytest.raises(HTTPException) as error:
        await service.create_payment(payer_uuid, items)

    assert error.value.status_code == 422
    assert error.value.detail == "The total payment exceeds BIGINT limits."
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
        [
            PaymentInput(
                amount="92233720368547758.07",
                payee_firm_uuid=payee_uuid,
                description="Maximum representable transfer",
            )
        ],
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
    idempotency_key = "retry-after-insert-failure"
    async with db_engine.begin() as connection:
        await connection.exec_driver_sql(
            "ALTER TABLE payments ADD CONSTRAINT ck_test_fail_insert "
            "CHECK (description <> 'forced test failure')"
        )

    try:
        with pytest.raises(IntegrityError):
            await service.create_payment(payer_uuid, items, idempotency_key=idempotency_key)

        assert await read_balance(db_engine, payer_uuid) == 1_000
        assert await read_balance(db_engine, payee_uuid) == 0
        assert await read_payment_count(db_engine, payer_uuid) == 0
    finally:
        async with db_engine.begin() as connection:
            await connection.exec_driver_sql(
                "ALTER TABLE payments DROP CONSTRAINT ck_test_fail_insert"
            )

    result = await service.create_payment(payer_uuid, items, idempotency_key=idempotency_key)
    assert result == PaymentResult(1, 100)
    assert await read_balance(db_engine, payer_uuid) == 900
    assert await read_balance(db_engine, payee_uuid) == 100
    assert await read_payment_count(db_engine, payer_uuid) == 1


async def test_concurrent_requests_cannot_overspend_one_payer(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(100)
    recipient_a_uuid = await firm_factory(0)
    recipient_b_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    request_a = make_payment_inputs([("0.80", recipient_a_uuid, "A")])
    request_b = make_payment_inputs([("0.80", recipient_b_uuid, "B")])
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        async with hold_firm_lock(db_engine, recipient_a_uuid) as blocker_pid:
            tasks.append(asyncio.create_task(service.create_payment(payer_uuid, request_a)))
            first_waiter = await wait_for_payment_lock_waiters(db_engine, 1)
            assert len(first_waiter) == 1
            first_pid = next(iter(first_waiter))
            assert first_waiter[first_pid] == [blocker_pid]

            tasks.append(asyncio.create_task(service.create_payment(payer_uuid, request_b)))
            waiters = await wait_for_payment_lock_waiters(db_engine, 2)
            assert len(waiters) == 2
            second_pid = next(pid for pid in waiters if pid != first_pid)
            assert first_pid in waiters[second_pid]
            assert len({first_pid, second_pid, blocker_pid}) == 3

        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        successes = [result for result in results if isinstance(result, PaymentResult)]
        errors = [result for result in results if isinstance(result, HTTPException)]
        assert len(successes) == 1
        assert len(errors) == 1
        assert errors[0].status_code == 422
        assert errors[0].detail == "The payer has insufficient funds."
        assert await read_balance(db_engine, payer_uuid) == 20
        assert await read_payment_count(db_engine, payer_uuid) == 1
    finally:
        await cancel_tasks(tasks)


async def test_concurrent_opposite_direction_transfers_are_safe(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    firm_a_uuid = await firm_factory(1_000)
    firm_b_uuid = await firm_factory(1_000)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    request_a = make_payment_inputs([("1", firm_b_uuid, "A to B")])
    request_b = make_payment_inputs([("1", firm_a_uuid, "B to A")])
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        async with hold_firm_lock(db_engine, firm_b_uuid) as blocker_pid:
            # The higher-ID payer locks the lower-ID participant first. The other
            # transfer then waits on that row instead of creating a lock cycle.
            tasks.append(asyncio.create_task(service.create_payment(firm_b_uuid, request_b)))
            first_waiter = await wait_for_payment_lock_waiters(db_engine, 1)
            assert len(first_waiter) == 1
            first_pid = next(iter(first_waiter))
            assert first_waiter[first_pid] == [blocker_pid]

            tasks.append(asyncio.create_task(service.create_payment(firm_a_uuid, request_a)))
            waiters = await wait_for_payment_lock_waiters(db_engine, 2)
            assert len(waiters) == 2
            second_pid = next(pid for pid in waiters if pid != first_pid)
            assert first_pid in waiters[second_pid]
            assert len({first_pid, second_pid, blocker_pid}) == 3

        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        assert results == [PaymentResult(1, 100), PaymentResult(1, 100)]
        assert await read_balance(db_engine, firm_a_uuid) == 1_000
        assert await read_balance(db_engine, firm_b_uuid) == 1_000
        assert await read_payment_count(db_engine, firm_a_uuid) == 1
        assert await read_payment_count(db_engine, firm_b_uuid) == 1
    finally:
        await cancel_tasks(tasks)


async def test_partially_overlapping_bulk_batches_credit_shared_recipient(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_a_uuid = await firm_factory(10_000)
    payer_b_uuid = await firm_factory(8_000)
    shared_payee_uuid = await firm_factory(5_000)
    unique_payee_a_uuid = await firm_factory(0)
    unique_payee_b_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    request_a = make_payment_inputs(
        [
            ("10", shared_payee_uuid, "A shared one"),
            ("15", shared_payee_uuid, "A shared two"),
            ("20", unique_payee_a_uuid, "A unique"),
        ]
    )
    request_b = make_payment_inputs(
        [("30", shared_payee_uuid, "B shared"), ("5", unique_payee_b_uuid, "B unique")]
    )
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        async with hold_firm_lock(db_engine, shared_payee_uuid) as blocker_pid:
            tasks.extend(
                [
                    asyncio.create_task(service.create_payment(payer_a_uuid, request_a)),
                    asyncio.create_task(service.create_payment(payer_b_uuid, request_b)),
                ]
            )
            waiters = await wait_for_payment_lock_waiters(db_engine, 2)
            assert len(waiters) == 2
            assert blocker_pid not in waiters
            assert len(set(waiters) | {blocker_pid}) == 3
            assert any(blocker_pid in blockers for blockers in waiters.values())
            assert all(
                set(blockers) <= set(waiters) | {blocker_pid} for blockers in waiters.values()
            )

        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        assert results == [PaymentResult(3, 4_500), PaymentResult(2, 3_500)]
        assert await read_balance(db_engine, payer_a_uuid) == 5_500
        assert await read_balance(db_engine, payer_b_uuid) == 4_500
        assert await read_balance(db_engine, shared_payee_uuid) == 10_500
        assert await read_balance(db_engine, unique_payee_a_uuid) == 2_000
        assert await read_balance(db_engine, unique_payee_b_uuid) == 500
        assert await read_payment_count(db_engine, payer_a_uuid) == 3
        assert await read_payment_count(db_engine, payer_b_uuid) == 2
    finally:
        await cancel_tasks(tasks)


async def test_same_key_requests_serialize_on_postgres_and_replay_once(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    service = BulkPaymentService(db_engine, batch_limit=1000)
    items = make_payment_inputs([("1", payee_uuid, "Concurrent key")])
    claim_ready = asyncio.Event()
    release_claim = asyncio.Event()
    owner_pid: list[int] = []
    claim = service._claim_idempotency_key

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

    monkeypatch.setattr(service, "_claim_idempotency_key", pause_after_claim)
    tasks: list[asyncio.Task[PaymentResult]] = []

    try:
        tasks.append(
            asyncio.create_task(
                service.create_payment(payer_uuid, items, idempotency_key="same-key")
            )
        )
        await asyncio.wait_for(claim_ready.wait(), timeout=2)
        tasks.append(
            asyncio.create_task(
                service.create_payment(payer_uuid, items, idempotency_key="same-key")
            )
        )
        waiters = await wait_for_payment_lock_waiters(db_engine, 1)
        assert len(waiters) == 1
        waiter_pid, blockers = next(iter(waiters.items()))
        assert blockers == owner_pid
        assert waiter_pid not in owner_pid

        release_claim.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
        assert results == [PaymentResult(1, 100), PaymentResult(1, 100)]
        assert await read_balance(db_engine, payer_uuid) == 900
        assert await read_balance(db_engine, payee_uuid) == 100
        assert await read_payment_count(db_engine, payer_uuid) == 1
    finally:
        release_claim.set()
        await cancel_tasks(tasks)
