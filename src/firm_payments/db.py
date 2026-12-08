from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from firm_payments.settings import Settings


def create_database_engine(settings: Settings) -> AsyncEngine:
    connect_options = (
        f"-c lock_timeout={settings.lock_timeout_ms}ms "
        f"-c statement_timeout={settings.statement_timeout_ms}ms"
    )
    return create_async_engine(
        settings.database_url,
        isolation_level="READ COMMITTED",
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout_seconds,
        pool_pre_ping=True,
        connect_args={"options": connect_options},
    )
