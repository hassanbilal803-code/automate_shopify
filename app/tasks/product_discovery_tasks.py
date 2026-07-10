"""
Module 1 (autonomous product discovery): Celery-beat task fanning out to
each configured trend provider, scoring + rejecting candidates
(app.services.product_discovery), and creating a Product row + enqueuing
process_product_created for every accepted one. From there, the
*existing, unchanged* Day 8-10 pipeline runs exactly as it does for a
webhook-sourced product -- AI enrichment, the quality filter, both
review gates (regulated-category + sampled), and publish (via the new
create_product branch for needs_shopify_product_creation rows). This
task only changes how the Product row gets created in the first place.

A bare Google Trends candidate (no supplier match, raw_cost=0) naturally
scores 0 via score_candidate's "no populated components" behavior and
never clears product_discovery_min_score -- no special-casing needed to
keep trend-only signals from becoming real (unsourceable) Product rows.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.trend_providers import (
    AliExpressClient,
    CJdropshippingClient,
    GoogleTrendsProvider,
    TrendProvider,
    TrendProviderError,
)
from app.models.guardrail_alert import AlertSeverity
from app.repositories import product_repo
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services.alerting import record_guardrail_alert
from app.services.product_discovery import is_rejected, score_candidate

logger = logging.getLogger("tasks.product_discovery")


def _build_providers(settings: Settings) -> dict[str, TrendProvider]:
    """Only providers with real configured credentials (or, for Google Trends, an explicit opt-in) participate."""
    providers: dict[str, TrendProvider] = {}
    if settings.cjdropshipping_api_base_url and settings.cjdropshipping_api_key:
        providers["cjdropshipping"] = CJdropshippingClient(
            base_url=settings.cjdropshipping_api_base_url, api_key=settings.cjdropshipping_api_key
        )
    if settings.aliexpress_api_base_url and settings.aliexpress_api_key:
        providers["aliexpress"] = AliExpressClient(
            base_url=settings.aliexpress_api_base_url, api_key=settings.aliexpress_api_key
        )
    if settings.product_discovery_enable_google_trends:
        providers["google_trends"] = GoogleTrendsProvider()
    return providers


async def _discover_trending_products_async() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)

    providers = _build_providers(settings)
    accepted_counts: dict[str, int] = {name: 0 for name in providers}

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                for name, provider in providers.items():
                    try:
                        candidates = await provider.discover(limit=50)
                    except TrendProviderError as exc:
                        await record_guardrail_alert(
                            name="product_discovery_provider_failed",
                            severity=AlertSeverity.WARNING,
                            message=f"provider={name} discovery failed: {exc}",
                            session=session,
                            provider=name,
                        )
                        logger.warning("provider=%s discovery failed: %s", name, exc)
                        continue

                    for candidate in candidates:
                        rejection_reason = is_rejected(
                            candidate,
                            min_supplier_rating=Decimal(str(settings.product_discovery_min_supplier_rating)),
                            max_shipping_days=settings.product_discovery_max_shipping_days,
                        )
                        if rejection_reason is not None:
                            logger.info(
                                "provider=%s candidate=%s rejected: %s",
                                name,
                                candidate.source_product_id,
                                rejection_reason,
                            )
                            continue

                        score = score_candidate(candidate)
                        min_score = Decimal(str(settings.product_discovery_min_score))
                        if score < min_score:
                            logger.info(
                                "provider=%s candidate=%s scored %s, below threshold %s",
                                name,
                                candidate.source_product_id,
                                score,
                                min_score,
                            )
                            continue

                        product = await product_repo.create_discovered_product(
                            session,
                            source_product_id=f"{name}:{candidate.source_product_id}",
                            market=MarketLocale.INTERNATIONAL,
                            category=candidate.category_hint or ProductCategory.OTHER,
                            raw_cost=candidate.raw_cost,
                            currency=candidate.currency,
                            raw_image_urls=candidate.image_urls,
                            raw_title=candidate.title,
                            raw_description=candidate.description,
                            origin=f"discovery:{name}",
                        )
                        accepted_counts[name] += 1
                        logger.info(
                            "provider=%s candidate=%s accepted score=%s product_id=%s",
                            name,
                            candidate.source_product_id,
                            score,
                            product.id,
                        )

                        # Imported here (not module scope) so importing
                        # this task doesn't require a configured Celery
                        # broker at import time -- same pattern as the
                        # webhook handlers' lazy task imports.
                        from app.tasks.product_pipeline import process_product_created

                        process_product_created.delay(product.id)
            finally:
                # AsyncSession does not commit on a clean exit -- see
                # app.tasks.product_pipeline's module docstring.
                await session.commit()
    finally:
        await engine.dispose()

    return accepted_counts


@celery_app.task
def discover_trending_products() -> dict[str, int]:
    accepted_counts = asyncio.run(_discover_trending_products_async())
    logger.info("discover_trending_products: accepted %s", accepted_counts)
    return accepted_counts
