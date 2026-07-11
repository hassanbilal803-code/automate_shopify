"""
Module 1 extension (post-publish lifecycle review): the pasted
workflow's own "Bad products? -> Remove product" step -- the one piece
of that ad-monitoring block buildable without a Meta/TikTok ad account
(pausing ads and increasing budget on winners both still need a real ad
account, BLOCKED-ON-HUMAN #11, unchanged). Purely Shopify-side: a
discovery-sourced product that's been live for at least
PRODUCT_LIFECYCLE_REVIEW_AFTER_DAYS with fewer than
PRODUCT_LIFECYCLE_MIN_ORDERS_REQUIRED real orders gets pulled from the
storefront -- reusing Day 11's exact `set_availability(is_available=False)`
mechanism (hide via DRAFT, not delete -- reversible by a human) rather
than a new destructive mutation.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.models.guardrail_alert import AlertSeverity
from app.models.product import Product
from app.repositories import order_line_item_repo, product_repo
from app.services.alerting import record_guardrail_alert
from app.services.product_lifecycle import is_underperforming

logger = logging.getLogger("tasks.product_lifecycle")


async def _review_one_product(
    session: AsyncSession, product: Product, *, settings: Settings, now: datetime, publisher: ShopifyPublisher
) -> bool:
    order_count = await order_line_item_repo.count_orders_for_product(session, product.shopify_product_id)
    if not is_underperforming(
        created_at=product.created_at,
        order_count=order_count,
        now=now,
        min_review_age_days=settings.product_lifecycle_review_after_days,
        min_orders_required=settings.product_lifecycle_min_orders_required,
    ):
        return False

    reason = (
        f"{order_count} order(s) after {settings.product_lifecycle_review_after_days}+ days live "
        f"(minimum required: {settings.product_lifecycle_min_orders_required})"
    )

    try:
        await publisher.set_availability(shopify_product_id=product.shopify_product_id, is_available=False)
    except ShopifyAdminError as exc:
        logger.warning(
            "review_underperforming_products: product_id=%s Shopify deactivation failed: %s", product.id, exc
        )
        await record_guardrail_alert(
            name="product_lifecycle_deactivation_failed",
            severity=AlertSeverity.WARNING,
            message=f"product_id={product.id}: {exc}",
            session=session,
            product_id=product.id,
        )
        return False

    await product_repo.mark_deactivated_underperforming(session, product, reason=reason)
    await record_guardrail_alert(
        name="product_deactivated_underperforming",
        severity=AlertSeverity.WARNING,
        message=f"product_id={product.id}: deactivated -- {reason}",
        session=session,
        product_id=product.id,
    )
    logger.info("review_underperforming_products: product_id=%s deactivated -- %s", product.id, reason)
    return True


async def _review_underperforming_products_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    now = datetime.now(timezone.utc)
    deactivated = 0

    try:
        if not (settings.shopify_store_domain and settings.shopify_admin_api_token):
            # Nothing to review -- same "not configured yet" honesty as
            # every other unconfigured integration in this codebase.
            return 0
        publisher = ShopifyPublisher(settings, redis_client=redis_client)

        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                try:
                    products = await product_repo.list_active_discovery_products(session)
                    for product in products:
                        if await _review_one_product(session, product, settings=settings, now=now, publisher=publisher):
                            deactivated += 1
                finally:
                    # AsyncSession does not commit on a clean exit -- see
                    # app.tasks.product_pipeline's module docstring.
                    await session.commit()
        finally:
            await engine.dispose()
    finally:
        await redis_client.aclose()

    return deactivated


@celery_app.task
def review_underperforming_products() -> int:
    deactivated = asyncio.run(_review_underperforming_products_async())
    logger.info("review_underperforming_products: deactivated %d products", deactivated)
    return deactivated
