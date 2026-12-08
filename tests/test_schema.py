from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import pytest
from sqlalchemy import BigInteger, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from firm_payments.tables import firms, payments


def test_firm_money_is_bigint_and_uuid_is_unique() -> None:
    assert isinstance(firms.c.balance_cents.type, BigInteger)
    assert firms.c.uuid.nullable is False
    assert any(
        constraint.name == "uq_firms_uuid"
        for constraint in firms.constraints
    )
    assert any(
        constraint.name == "ck_firms_balance_nonnegative"
        for constraint in firms.constraints
    )


def test_payment_money_is_bigint_and_references_both_firms() -> None:
    assert isinstance(payments.c.amount_cents.type, BigInteger)
    assert payments.c.amount_cents.nullable is False
    assert len(payments.c.payer_firm_id.foreign_keys) == 1
    assert len(payments.c.payee_firm_id.foreign_keys) == 1
    assert {constraint.name for constraint in payments.constraints} >= {
        "ck_payments_amount_positive",
        "ck_payments_distinct_firms",
    }


async def test_migrated_database_enforces_financial_constraints(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(1_000)
    payee_uuid = await firm_factory(0)
    async with db_engine.connect() as connection:
        payer_id = await connection.scalar(
            select(firms.c.id).where(firms.c.uuid == str(payer_uuid))
        )
        payee_id = await connection.scalar(
            select(firms.c.id).where(firms.c.uuid == str(payee_uuid))
        )
    assert payer_id is not None
    assert payee_id is not None

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert(firms).values(
                    name="Negative balance",
                    balance_cents=-1,
                    uuid=str(uuid4()),
                )
            )

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert(payments).values(
                    payer_firm_id=payer_id,
                    payee_firm_id=payee_id,
                    amount_cents=0,
                    description="Zero amount",
                )
            )

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert(payments).values(
                    payer_firm_id=payer_id,
                    payee_firm_id=payer_id,
                    amount_cents=1,
                    description="Self payment",
                )
            )

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as connection:
            await connection.execute(
                insert(payments).values(
                    payer_firm_id=payer_id,
                    payee_firm_id=9_223_372_036_854_775_807,
                    amount_cents=1,
                    description="Unknown payee id",
                )
            )
