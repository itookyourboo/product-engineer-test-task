from __future__ import annotations

import pytest
from sqlalchemy import text

from firm_payments.db import create_database_engine
from firm_payments.settings import Settings


@pytest.mark.asyncio
async def test_async_database_engine_connects() -> None:
    engine = create_database_engine(Settings())
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_database_timeouts_are_configurable() -> None:
    settings = Settings(_env_file=None, lock_timeout_ms=250, statement_timeout_ms=1200)
    engine = create_database_engine(settings)
    try:
        async with engine.connect() as connection:
            lock_timeout = await connection.scalar(text("SHOW lock_timeout"))
            statement_timeout = await connection.scalar(text("SHOW statement_timeout"))
        assert lock_timeout == "250ms"
        assert statement_timeout == "1200ms"
    finally:
        await engine.dispose()
