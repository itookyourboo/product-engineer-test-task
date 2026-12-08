from __future__ import annotations

import asyncio

from sqlalchemy.dialects.postgresql import insert

from firm_payments.db import create_database_engine
from firm_payments.settings import Settings
from firm_payments.tables import firms

SAMPLE_FIRMS = (
    {
        "name": "Pinecrest CPA Group",
        "balance_cents": 5_000_000,
        "uuid": "3f1c9a2e-7b4d-4c1e-9a55-2d8e6f0b7c41",
    },
    {
        "name": "Lopez Bookkeeping",
        "balance_cents": 50_000,
        "uuid": "8b2e4c71-0d3a-4f6e-b1c9-5a7d2e9f4c10",
    },
    {
        "name": "Nair Tax Services",
        "balance_cents": 200_000,
        "uuid": "e5f18b3c-2a9d-4c07-8e6b-1d4a7f9c3b25",
    },
)


async def seed_sample_data() -> None:
    settings = Settings()
    engine = create_database_engine(settings)
    statement = (
        insert(firms).values(SAMPLE_FIRMS).on_conflict_do_nothing(index_elements=[firms.c.uuid])
    )

    try:
        async with engine.begin() as connection:
            await connection.execute(statement)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed_sample_data())
