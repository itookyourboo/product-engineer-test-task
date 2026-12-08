from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import UUID, uuid4

import pytest_asyncio
from sqlalchemy import delete, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncEngine

from firm_payments.db import create_database_engine
from firm_payments.settings import Settings
from firm_payments.tables import firms, idempotency_records, payments


@pytest_asyncio.fixture
async def db_engine() -> AsyncIterator[AsyncEngine]:
    settings = Settings(_env_file=None)
    engine = create_database_engine(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def firm_factory(
    db_engine: AsyncEngine,
) -> AsyncIterator[Callable[[int], Awaitable[UUID]]]:
    created_uuids: list[UUID] = []

    async def create_firm(balance_cents: int) -> UUID:
        firm_uuid = uuid4()
        async with db_engine.begin() as connection:
            await connection.execute(
                insert(firms).values(
                    name="Test Firm",
                    balance_cents=balance_cents,
                    uuid=str(firm_uuid),
                )
            )
        created_uuids.append(firm_uuid)
        return firm_uuid

    yield create_firm

    if created_uuids:
        async with db_engine.begin() as connection:
            firm_ids = list(
                (
                    await connection.execute(
                        select(firms.c.id).where(
                            firms.c.uuid.in_([str(item) for item in created_uuids])
                        )
                    )
                ).scalars()
            )
            if firm_ids:
                await connection.execute(
                    delete(idempotency_records).where(
                        idempotency_records.c.payer_firm_uuid.in_(
                            [str(item) for item in created_uuids]
                        )
                    )
                )
                await connection.execute(
                    delete(payments).where(
                        or_(
                            payments.c.payer_firm_id.in_(firm_ids),
                            payments.c.payee_firm_id.in_(firm_ids),
                        )
                    )
                )
                await connection.execute(delete(firms).where(firms.c.id.in_(firm_ids)))
