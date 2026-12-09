"""The migrations build exactly the schema the models describe, and replicas refuse a stale schema."""

from __future__ import annotations

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from app.config import Settings
from app.db.migrate import SchemaOutOfDate, ensure_schema_at_head, head_revision
from app.db.models import Base
from app.db.session import Database


async def test_models_and_migrations_have_no_drift(database_url: str):
    db = Database(Settings(database_url=database_url, db_pool_size=1, db_max_overflow=0))
    try:
        async with db.engine.connect() as conn:
            diff = await conn.run_sync(
                lambda c: compare_metadata(MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata)
            )
        assert diff == [], f"models differ from migrations; add a revision: {diff}"
    finally:
        await db.dispose()


async def test_startup_check_rejects_an_out_of_date_schema(database_url: str):
    db = Database(Settings(database_url=database_url, db_pool_size=1, db_max_overflow=0))
    try:
        await ensure_schema_at_head(db.engine)  # at head: passes
        async with db.engine.begin() as conn:
            await conn.execute(text("UPDATE alembic_version SET version_num = 'old'"))
        with pytest.raises(SchemaOutOfDate):
            await ensure_schema_at_head(db.engine)
    finally:
        async with db.engine.begin() as conn:
            await conn.execute(text("UPDATE alembic_version SET version_num = :h"), {"h": head_revision()})
        await db.dispose()
