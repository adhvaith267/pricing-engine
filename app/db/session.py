"""Async Postgres engine and Redis client factories."""

from __future__ import annotations

import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.db.models import Base

SCHEMA_LOCK_KEY = 727_001


class Database:
    """Owns the SQLAlchemy engine and session factory."""

    def __init__(self, settings: Settings) -> None:
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=30,
        )
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> AsyncSession:
        return self.sessionmaker()

    async def create_schema(self) -> None:
        """Idempotent DDL; the advisory lock serialises replicas starting at the same time."""
        async with self.engine.begin() as conn:
            await conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SCHEMA_LOCK_KEY})
            await conn.run_sync(Base.metadata.create_all)

    async def warm_pool(self, n: int) -> None:
        """Open ``n`` pooled connections up front so the first burst of traffic doesn't pay for connects."""
        conns = [await self.engine.connect() for _ in range(n)]
        for c in conns:
            await c.close()

    async def ping(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def dispose(self) -> None:
        await self.engine.dispose()


def make_redis(url: str) -> aioredis.Redis:
    return aioredis.from_url(url, decode_responses=True)
