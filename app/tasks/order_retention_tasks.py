"""
P0.4 [CRITICAL]: scheduled retention/deletion procedure for checkout PII
on Order rows -- mirrors app.tasks.whatsapp_tasks' transcript purge (Day
14) exactly, applied to a different table. See
app.repositories.order_repo.scrub_expired_order_pii for what "scrub"
means here and why it isn't a full row delete.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.repositories import order_repo

logger = logging.getLogger("tasks.order_retention")


async def _scrub_expired_order_pii_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                scrubbed = await order_repo.scrub_expired_order_pii(
                    session, retention_days=settings.order_pii_retention_days
                )
            finally:
                await session.commit()
        return scrubbed
    finally:
        await engine.dispose()


@celery_app.task
def scrub_expired_order_pii() -> int:
    """P0.4 [CRITICAL]: scheduled via Celery beat -- see app/core/celery_app.py's beat_schedule."""
    scrubbed = asyncio.run(_scrub_expired_order_pii_async())
    logger.info("scrubbed PII on %d expired order rows", scrubbed)
    return scrubbed
