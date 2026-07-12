"""
3D Model Generation Engine: generates a real 3D model (GLB, via
app.integrations.three_d_generation) from a product's best available
photo and attaches it to the corresponding Shopify product, entirely in
the background -- app.tasks.product_pipeline enqueues this right after a
product publishes, so a slow/queued GPU generation never blocks
publishing itself (the user's explicit ask).

Same "own engine/Redis client per task invocation, asyncio.run() once"
shape as app/tasks/product_pipeline.py -- see that module's docstring
for why (a Celery worker gives each task a fresh event loop, and an
asyncpg/redis.asyncio connection is bound to the loop that created it).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import redis.asyncio as redis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.integrations.three_d_generation import ThreeDGenerationError, get_three_d_provider
from app.repositories import product_repo

logger = logging.getLogger("tasks.three_d_generation")

# Exponential backoff base -- the user's explicit ask ("retry failed
# generations with exponential backoff"). 30s, 60s, 120s, 240s, 480s,
# 960s across 6 retries (~31 minutes total) before giving up and logging
# a permanent failure -- long enough to ride out a GPU host restarting
# or a transient network blip, short enough not to leave a product
# without its 3D model for hours on a real failure.
RETRY_BASE_DELAY_SECONDS = 30
RETRY_MAX_DELAY_SECONDS = 3600
MAX_RETRIES = 6


class _TransientThreeDError(Exception):
    """Wraps a retryable 3D-generation/attach failure for Celery's self.retry()."""


def _compute_retry_countdown(retries: int) -> int:
    """Exponential backoff: 30s, 60s, 120s, ... capped at RETRY_MAX_DELAY_SECONDS."""
    return min(RETRY_BASE_DELAY_SECONDS * (2**retries), RETRY_MAX_DELAY_SECONDS)


async def _generate_three_d_model_async(product_id: int, *, source_image_url: str) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                await _generate_and_attach(
                    session,
                    product_id,
                    source_image_url=source_image_url,
                    settings=settings,
                    redis_client=redis_client,
                )
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def _generate_and_attach(
    session: AsyncSession, product_id: int, *, source_image_url: str, settings: Settings, redis_client: Redis
) -> None:
    product = await product_repo.get_by_id(session, product_id)
    if product is None:
        logger.error("generate_three_d_model: product_id=%s not found", product_id)
        return

    if product.shopify_product_id is None:
        # Should not happen in practice -- this task is only ever
        # enqueued right after a successful publish -- but a defensive
        # check is cheap and turns a would-be crash into a clear log line.
        logger.warning(
            "generate_three_d_model: product_id=%s has no shopify_product_id yet, skipping", product_id
        )
        return

    if product.three_d_model_url and product.three_d_model_source_image_url == source_image_url:
        # Reuse existing models instead of regenerating duplicates (the
        # user's explicit ask) -- this product already has a model for
        # this exact source image; nothing changed since the last
        # successful generation.
        logger.info(
            "generate_three_d_model: product_id=%s already has a 3D model for this source image, reusing (%s)",
            product_id,
            product.three_d_model_url,
        )
        return

    provider = get_three_d_provider(settings)
    if provider is None:
        logger.info(
            "generate_three_d_model: product_id=%s 3D generation disabled or not configured, skipping",
            product_id,
        )
        return

    try:
        result = await provider.generate_model(image_url=source_image_url, product_identifier=str(product_id))
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        attached_model_url = await publisher.attach_model_3d(
            shopify_product_id=product.shopify_product_id,
            model_url=result.model_url,
            model_bytes=result.model_bytes,
            alt_text=product.title or product.raw_title,
        )
    except (ThreeDGenerationError, ShopifyAdminError) as exc:
        logger.warning(
            "generate_three_d_model: product_id=%s generation/attach failed (will retry): %s", product_id, exc
        )
        raise _TransientThreeDError(str(exc)) from exc

    await product_repo.save_three_d_model(
        session,
        product,
        model_url=attached_model_url,
        source_image_url=source_image_url,
        generated_at=datetime.now(timezone.utc),
    )
    logger.info(
        "generate_three_d_model: product_id=%s 3D model generated and attached: %s", product_id, attached_model_url
    )


@celery_app.task(bind=True, max_retries=MAX_RETRIES)
def generate_three_d_model_for_product(self, product_id: int, *, source_image_url: str) -> None:
    try:
        asyncio.run(_generate_three_d_model_async(product_id, source_image_url=source_image_url))
    except _TransientThreeDError as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "generate_three_d_model: product_id=%s permanently failed after %d retries: %s",
                product_id,
                self.request.retries,
                exc,
            )
        raise self.retry(exc=exc, countdown=_compute_retry_countdown(self.request.retries))
