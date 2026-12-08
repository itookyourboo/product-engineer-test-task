from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from firm_payments.settings import Settings


def create_database_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        pool_timeout=5,
        connect_args={"options": "-c lock_timeout=2000ms -c statement_timeout=5000ms"},
    )
