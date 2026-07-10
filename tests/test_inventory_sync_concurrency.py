"""
Day 25 failover drill: proves product_repo.record_inventory_sync_failure's
atomic SQL increment actually holds under genuine concurrency -- the bug
this replaced (a read-then-write on the ORM attribute) was found live: two
overlapping executions of the same at-least-once Celery task each read the
same starting count and each wrote back count+1, silently losing one of
the two increments.

Uses real, separate engines/sessions per concurrent call (not the
transaction-per-test `db_session` fixture used elsewhere in this suite,
which shares one connection and so can't reproduce a genuine
read-then-write race). Self-skips without a live Postgres.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.repositories import product_repo
from app.schemas.enrichment import MarketLocale, ProductCategory

pytestmark = pytest.mark.asyncio

DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/shopify_automation"


async def _check_postgres_reachable():
    engine = create_async_engine(DATABASE_URL)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        pytest.skip(f"no live Postgres reachable at {DATABASE_URL}: {exc}")
    await engine.dispose()


async def _record_failure_in_own_session(product_id: int) -> None:
    """Mirrors how each Celery task invocation opens its own fresh engine/session -- see app/tasks/inventory_sync_tasks.py."""
    engine = create_async_engine(DATABASE_URL)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            product = await product_repo.get_by_id(session, product_id)
            await product_repo.record_inventory_sync_failure(session, product)
            await session.commit()
    finally:
        await engine.dispose()


async def test_concurrent_failure_recordings_do_not_lose_updates():
    await _check_postgres_reachable()

    engine = create_async_engine(DATABASE_URL)
    source_id = f"concurrency-drill-{uuid.uuid4().hex[:12]}"
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            product = await product_repo.upsert_ingested_product(
                session,
                source_product_id=source_id,
                market=MarketLocale.INTERNATIONAL,
                category=ProductCategory.HOME,
                raw_cost=Decimal("5.00"),
                currency="USD",
                raw_image_urls=["https://cdn.example.com/a.jpg"],
                raw_title="Concurrency Drill Widget",
            )
            await session.commit()
            product_id = product.id

        concurrency = 10
        await asyncio.gather(*[_record_failure_in_own_session(product_id) for _ in range(concurrency)])

        async with AsyncSession(engine, expire_on_commit=False) as session:
            reloaded = await product_repo.get_by_id(session, product_id)
            assert reloaded.inventory_sync_consecutive_failures == concurrency
    finally:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await session.execute(text("DELETE FROM products WHERE source_product_id = :sid"), {"sid": source_id})
            await session.commit()
        await engine.dispose()
