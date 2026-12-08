from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from firm_payments.tables import firms


async def test_database_rejects_negative_firm_balances(
    db_engine: AsyncEngine,
    firm_factory: Callable[[int], Awaitable[UUID]],
) -> None:
    payer_uuid = await firm_factory(100)

    with pytest.raises(IntegrityError):
        async with db_engine.begin() as connection:
            await connection.execute(
                update(firms).where(firms.c.uuid == str(payer_uuid)).values(balance_cents=-1)
            )
