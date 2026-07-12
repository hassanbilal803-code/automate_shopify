"""
Video Generation Engine: generates a short product-showcase video (via
app.integrations.video_generation -- SlideshowVideoProvider by default,
SelfHostedVideoProvider/LTX-Video when a real GPU host is configured)
from a product's best available photo(s) and attaches it to the
corresponding Shopify product, entirely in the background --
app.tasks.product_pipeline enqueues this right after a product
publishes, alongside app.tasks.three_d_generation_tasks, so generation
never blocks publishing itself.

Structurally identical to app/tasks/three_d_generation_tasks.py -- same
per-task engine/Redis client, same asyncio.run() shape, same exponential
backoff constants and retry wrapper pattern. See that module's docstring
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
from app.integrations.video_generation import VideoGenerationError, get_video_provider
from app.repositories import product_repo

logger = logging.getLogger("tasks.video_generation")

# Same exponential backoff shape as three_d_generation_tasks.py: 30s,
# 60s, 120s, 240s, 480s, 960s across 6 retries (~31 minutes total)
# before giving up and logging a permanent failure.
RETRY_BASE_DELAY_SECONDS = 30
RETRY_MAX_DELAY_SECONDS = 3600
MAX_RETRIES = 6


class _TransientVideoError(Exception):
    """Wraps a retryable video-generation/attach failure for Celery's self.retry()."""


def _compute_retry_countdown(retries: int) -> int:
    """Exponential backoff: 30s, 60s, 120s, ... capped at RETRY_MAX_DELAY_SECONDS."""
    return min(RETRY_BASE_DELAY_SECONDS * (2**retries), RETRY_MAX_DELAY_SECONDS)


def _dedup_key(source_image_urls: list[str]) -> str:
    """
    SlideshowVideoProvider can use more than one source image (unlike
    the 3D/LTX-Video paths, which only ever anchor on one) -- the dedup
    key stored on `Product.product_video_source_image_url` is the full
    joined set, so a product only skips regeneration when its *entire*
    image set (not just the first image) is unchanged. Truncated to fit
    the column (String(1000), same as the URL columns it sits next to)
    -- a truncated-but-stable key still works correctly for dedup
    comparison, it just isn't human-decodable back into individual URLs
    past that point.
    """
    return "|".join(source_image_urls)[:1000]


async def _generate_product_video_async(
    product_id: int, *, source_image_urls: list[str], product_title: str
) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                await _generate_and_attach(
                    session,
                    product_id,
                    source_image_urls=source_image_urls,
                    product_title=product_title,
                    settings=settings,
                    redis_client=redis_client,
                )
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def _generate_and_attach(
    session: AsyncSession,
    product_id: int,
    *,
    source_image_urls: list[str],
    product_title: str,
    settings: Settings,
    redis_client: Redis,
) -> None:
    product = await product_repo.get_by_id(session, product_id)
    if product is None:
        logger.error("generate_product_video: product_id=%s not found", product_id)
        return

    if product.shopify_product_id is None:
        logger.warning(
            "generate_product_video: product_id=%s has no shopify_product_id yet, skipping", product_id
        )
        return

    dedup_key = _dedup_key(source_image_urls)
    if product.product_video_url and product.product_video_source_image_url == dedup_key:
        # Reuse existing videos instead of regenerating duplicates, same
        # dedup convention as three_d_generation_tasks.
        logger.info(
            "generate_product_video: product_id=%s already has a video for this source image set, reusing (%s)",
            product_id,
            product.product_video_url,
        )
        return

    provider = get_video_provider(settings)
    if provider is None:
        logger.info(
            "generate_product_video: product_id=%s video generation disabled or not configured, skipping",
            product_id,
        )
        return

    try:
        result = await provider.generate_product_video(
            image_urls=source_image_urls, product_title=product_title, product_identifier=str(product_id)
        )
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        attached_video_url = await publisher.attach_product_video(
            shopify_product_id=product.shopify_product_id,
            video_url=result.video_url,
            video_bytes=result.video_bytes,
            alt_text=product.title or product.raw_title,
        )
    except (VideoGenerationError, ShopifyAdminError) as exc:
        logger.warning(
            "generate_product_video: product_id=%s generation/attach failed (will retry): %s", product_id, exc
        )
        raise _TransientVideoError(str(exc)) from exc

    await product_repo.save_product_video(
        session,
        product,
        video_url=attached_video_url,
        source_image_url=dedup_key,
        generated_at=datetime.now(timezone.utc),
    )
    logger.info(
        "generate_product_video: product_id=%s video generated and attached: %s", product_id, attached_video_url
    )


@celery_app.task(bind=True, max_retries=MAX_RETRIES)
def generate_product_video_for_product(
    self, product_id: int, *, source_image_urls: list[str], product_title: str
) -> None:
    try:
        asyncio.run(
            _generate_product_video_async(
                product_id, source_image_urls=source_image_urls, product_title=product_title
            )
        )
    except _TransientVideoError as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "generate_product_video: product_id=%s permanently failed after %d retries: %s",
                product_id,
                self.request.retries,
                exc,
            )
        raise self.retry(exc=exc, countdown=_compute_retry_countdown(self.request.retries))
