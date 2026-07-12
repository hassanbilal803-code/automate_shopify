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

A bare Google Trends/web-search candidate (no supplier match, raw_cost=0)
naturally scores 0 via score_candidate's "no populated components"
behavior and never clears product_discovery_min_score -- no
special-casing needed to keep trend-only signals from becoming real
(unsourceable) Product rows.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
A Redis client is created alongside the DB engine (unlike Module 1's
original providers, which needed no Redis) specifically for
WebTrendSearchProvider's shared AI daily spend-cap check.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

import redis.asyncio as redis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.trend_providers import (
    A1688Client,
    AlibabaClient,
    AliExpressClient,
    AmazonProductAdvertisingClient,
    CJdropshippingClient,
    EtsyClient,
    GoogleTrendsProvider,
    TemuClient,
    TikTokShopClient,
    TrendProvider,
    TrendProviderError,
    WebTrendSearchProvider,
)
from app.models.guardrail_alert import AlertSeverity
from app.repositories import product_repo
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services.alerting import record_guardrail_alert
from app.services.product_discovery import (
    ScoredCandidate,
    is_rejected,
    rank_and_cap,
    score_candidate,
    select_cheapest_across_providers,
)

logger = logging.getLogger("tasks.product_discovery")


def _build_providers(settings: Settings, redis_client: Redis) -> dict[str, TrendProvider]:
    """Only providers with real configured credentials (or, for Google Trends/web search, an explicit opt-in) participate."""
    providers: dict[str, TrendProvider] = {}
    if settings.cjdropshipping_api_base_url and settings.cjdropshipping_api_key:
        providers["cjdropshipping"] = CJdropshippingClient(
            base_url=settings.cjdropshipping_api_base_url, api_key=settings.cjdropshipping_api_key
        )
    if settings.aliexpress_api_base_url and settings.aliexpress_api_key:
        providers["aliexpress"] = AliExpressClient(
            base_url=settings.aliexpress_api_base_url, api_key=settings.aliexpress_api_key
        )
    if settings.temu_api_base_url and settings.temu_api_key:
        providers["temu"] = TemuClient(base_url=settings.temu_api_base_url, api_key=settings.temu_api_key)
    if settings.etsy_api_base_url and settings.etsy_api_key:
        providers["etsy"] = EtsyClient(base_url=settings.etsy_api_base_url, api_key=settings.etsy_api_key)
    if settings.amazon_paapi_access_key and settings.amazon_paapi_secret_key and settings.amazon_paapi_partner_tag:
        providers["amazon_paapi"] = AmazonProductAdvertisingClient(
            access_key=settings.amazon_paapi_access_key,
            secret_key=settings.amazon_paapi_secret_key,
            partner_tag=settings.amazon_paapi_partner_tag,
            region=settings.amazon_paapi_region,
            host=settings.amazon_paapi_host,
        )
    if settings.alibaba_api_base_url and settings.alibaba_app_key and settings.alibaba_app_secret:
        providers["alibaba"] = AlibabaClient(
            base_url=settings.alibaba_api_base_url,
            app_key=settings.alibaba_app_key,
            app_secret=settings.alibaba_app_secret,
        )
    if settings.a1688_api_base_url and settings.a1688_app_key and settings.a1688_app_secret:
        providers["1688"] = A1688Client(
            base_url=settings.a1688_api_base_url,
            app_key=settings.a1688_app_key,
            app_secret=settings.a1688_app_secret,
            cny_to_usd_rate=Decimal(str(settings.cny_to_usd_rate)),
        )
    if (
        settings.tiktok_shop_api_base_url
        and settings.tiktok_shop_app_key
        and settings.tiktok_shop_app_secret
        and settings.tiktok_shop_access_token
    ):
        providers["tiktok_shop"] = TikTokShopClient(
            base_url=settings.tiktok_shop_api_base_url,
            app_key=settings.tiktok_shop_app_key,
            app_secret=settings.tiktok_shop_app_secret,
            access_token=settings.tiktok_shop_access_token,
        )
    if settings.product_discovery_enable_google_trends:
        providers["google_trends"] = GoogleTrendsProvider()
    if settings.product_discovery_enable_web_search and settings.gemini_api_key:
        providers["web_trend_search"] = WebTrendSearchProvider(settings=settings, redis_client=redis_client)
    return providers


async def _discover_trending_products_async(*, max_new_products: int | None = None) -> dict[str, int]:
    """
    `max_new_products` overrides `Settings.product_discovery_max_new_products_per_run`
    for this one run only -- `None` (every existing caller, including the
    Celery-beat-scheduled `discover_trending_products` task below) keeps
    today's behavior exactly. Real caller: `scripts/discover_products.py`,
    which asks a human how many trending products they want this specific
    run to find, rather than only ever using the one fixed default.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    providers = _build_providers(settings, redis_client)
    accepted_counts: dict[str, int] = {name: 0 for name in providers}

    try:
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                try:
                    # Every provider's passing candidates are collected
                    # into one flat pool first -- cross-provider "cheapest
                    # supplier wins" dedup and the top-N cap (both below)
                    # only make sense evaluated across *all* of this run's
                    # candidates at once, not per-provider in isolation.
                    scored_candidates: list[ScoredCandidate] = []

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

                            scored_candidates.append(ScoredCandidate(provider_name=name, candidate=candidate, score=score))

                    deduped = select_cheapest_across_providers(scored_candidates)
                    effective_max = (
                        max_new_products
                        if max_new_products is not None
                        else settings.product_discovery_max_new_products_per_run
                    )
                    winners = rank_and_cap(deduped, max_count=effective_max)

                    for winner in winners:
                        name = winner.provider_name
                        candidate = winner.candidate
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
                            source_url=candidate.source_url,
                        )
                        accepted_counts[name] += 1
                        logger.info(
                            "provider=%s candidate=%s accepted score=%s product_id=%s",
                            name,
                            candidate.source_product_id,
                            winner.score,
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
    finally:
        await redis_client.aclose()

    return accepted_counts


@celery_app.task
def discover_trending_products() -> dict[str, int]:
    accepted_counts = asyncio.run(_discover_trending_products_async())
    logger.info("discover_trending_products: accepted %s", accepted_counts)
    return accepted_counts
