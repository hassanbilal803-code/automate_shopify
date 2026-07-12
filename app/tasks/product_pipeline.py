"""
Day 8-10: the product-created webhook enqueues `process_product_created`,
which owns the full enrichment -> quality filter -> pricing -> publish
pipeline for one product.

Each task invocation creates its own SQLAlchemy engine and Redis client and
disposes of them at the end, rather than reusing the FastAPI process's
`lru_cache`'d `get_engine()`/`get_redis()`. Those are cached per-event-loop;
a Celery worker calls `asyncio.run()` once per task, which is a *new* event
loop every time, and an asyncpg/redis.asyncio connection created on one loop
cannot be used from another. See app/core/celery_app.py for the longer
version of this note.
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import redis.asyncio as redis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.ai.enrichment_client import EnrichmentError, EnrichmentRefused, EnrichmentValidationError, enrich_product
from app.ai.spend_tracker import AISpendCapExceeded
from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.image_generation import ImageGenerationError, get_image_provider
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.models.product import Product, ProductStatus
from app.repositories import product_repo
from app.schemas.enrichment import MarketLocale
from app.services.pricing import calculate_domestic_price, calculate_international_price
from app.services.quality_filters import check_listing_quality
from app.services.review_sampling import should_sample_for_review

logger = logging.getLogger("tasks.product_pipeline")

# Distinct from Celery's own retry countdown for transient API errors:
# the spend cap doesn't reset until the next UTC day, so retrying every
# few seconds would just hammer the cap check for hours. An hour is a
# reasonable compromise between "don't lose the day's remaining budget
# the moment it frees up" and "don't retry-storm Redis".
SPEND_CAP_RETRY_COUNTDOWN_SECONDS = 3600


class _TransientPipelineError(Exception):
    """
    Wraps a retryable failure so the sync Celery task can call self.retry()
    with the right countdown.

    `countdown` has a default (unlike a bare required kwarg) because
    Celery's result backend pickles task exceptions to store/transmit them,
    and the default `Exception.__reduce__` reconstructs via
    `cls(*self.args)` -- i.e. `_TransientPipelineError(message)` with no
    keyword arguments. A required-keyword-only `countdown` broke that
    reconstruction and silently downgraded every instance to Celery's
    `UnpickleableExceptionWrapper` instead of the real exception.
    """

    def __init__(self, message: str, *, countdown: int = 30):
        self.countdown = countdown
        super().__init__(message)


async def _quality_price_review_and_publish(
    session: AsyncSession, product: Product, *, product_id: int, settings: Settings, redis_client: Redis
) -> None:
    """
    The post-enrichment half of the pipeline: quality filter -> pricing ->
    review gate -> publish. Reads enrichment output directly off `product`
    (title/bullet_points/seo_search_terms/requires_full_review, all
    written by apply_enrichment) rather than taking a separately-parsed
    EnrichedListing -- this is what lets scripts/approve_reviewed_product.py
    resume a previously-held product from here without re-calling the AI provider
    (the product's already enriched; re-enriching would cost real AI
    spend for no reason and could even produce a *different* draft than
    what the human actually reviewed).

    Shared by _run_pipeline (the normal fresh-webhook path, called right
    after enrichment) and the resume path. The two review-gate checks
    below both key off `product.reviewed_at`, which the resume path sets
    *before* calling this function -- so no separate "skip the gate"
    parameter is needed; the same gate logic naturally lets a reviewed
    product through.
    """
    # User's explicit ask: real professional product photos instead of
    # whatever (often missing/low-quality/irrelevant) image(s) a
    # discovery source itself reported -- computed here, before the
    # quality filter, not at the create_product call site further down,
    # specifically so a discovery candidate with *no* source image isn't
    # auto-deleted for missing images when a real photo is one generation
    # call away. Only for needs_shopify_product_creation (discovery)
    # products -- publish_product's AutoDS-imported products already have
    # real photos AutoDS uploaded directly to Shopify, which this app
    # never even sees the URLs for, so there's nothing to generate around
    # there. Best-effort only -- a generation hiccup must never turn into
    # a bad quality-filter deletion or a blocked publish, so this falls
    # back to the source's own images (or none, same as before this
    # existed) on any failure.
    image_urls = product.raw_image_urls
    image_alt_texts = product.image_alt_texts
    if product.needs_shopify_product_creation:
        image_provider = get_image_provider(settings)
        if image_provider is not None:
            try:
                image_urls = await image_provider.generate_image_urls(
                    product_title=product.title or product.raw_title,
                    count=settings.product_image_generation_count,
                )
                # The enrichment-written alt texts describe the
                # *original* source images (e.g. "front view") -- they
                # don't correspond to these newly-generated ones, so
                # every generated image gets the same simple, accurate
                # caption instead of a stale or misaligned one.
                image_alt_texts = [product.title or product.raw_title] * len(image_urls)
            except ImageGenerationError as exc:
                logger.warning(
                    "product_id=%s image generation failed, falling back to source images: %s",
                    product_id,
                    exc,
                )

    quality = check_listing_quality(
        image_urls=image_urls,
        title=product.title,
        bullet_points=product.bullet_points,
    )
    if not quality.passed:
        reason = ", ".join(issue.value for issue in quality.issues)
        await product_repo.mark_deleted(session, product, reason=f"quality filter: {reason}")
        logger.info("product_id=%s deleted by quality filter: %s", product_id, reason)
        return

    if product.market == MarketLocale.PAKISTAN_DOMESTIC:
        listed_price = calculate_domestic_price(
            cost=product.raw_cost,
            courier_fee=Decimal(str(settings.domestic_default_courier_fee_pkr)),
            cost_multiplier=Decimal(str(settings.domestic_cost_multiplier)),
            rto_penalty_buffer=Decimal(str(settings.domestic_rto_buffer_pkr)),
            rounding_increment=Decimal(str(settings.domestic_rounding_increment_pkr)),
        )
    else:
        listed_price = calculate_international_price(
            product.raw_cost,
            cost_multiplier=Decimal(str(settings.intl_cost_multiplier)),
            flat_fee=Decimal(str(settings.intl_flat_fee_usd)),
        )

    await product_repo.apply_pricing(session, product, listed_price=listed_price)

    if product.requires_full_review and not product.reviewed_at:
        # Day 8 [HIGH]: regulated categories stop here in Draft, awaiting
        # human approval (scripts/approve_reviewed_product.py) -- never
        # auto-publish a health/beauty/electronics listing.
        await product_repo.mark_pending_review(session, product)
        logger.info("product_id=%s held for full human review (regulated category)", product_id)
        return

    if not product.reviewed_at and should_sample_for_review(
        random_value=random.random(), sample_rate=settings.enrichment_review_sample_rate
    ):
        # Day 8 [HIGH]: the *other* half of the review-queue requirement --
        # even outside regulated categories, some fraction of AI-enriched
        # listings get spot-checked before going live, to catch
        # enrichment quality drift before a customer complaint does.
        await product_repo.mark_pending_review(session, product)
        logger.info("product_id=%s sampled for human review (non-regulated)", product_id)
        return

    # Real inventory tracking, found missing live this session (a user
    # screenshot showed a real published product's variant with
    # "Inventory not tracked"). A real per-product supplier count only
    # exists once the Day 11 sync daemon has run at least once for this
    # product -- a brand-new product falls back to the named,
    # env-overridable placeholder quantity (see
    # Settings.inventory_default_initial_quantity's own docstring for
    # why CONTINUE inventory policy makes that safe).
    inventory_quantity = (
        product.supplier_stock_quantity
        if product.supplier_stock_quantity is not None
        else settings.inventory_default_initial_quantity
    )

    try:
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        if product.needs_shopify_product_creation:
            # Module 1 (autonomous product discovery): this product was
            # never imported into Shopify by AutoDS -- it doesn't exist
            # there at all yet, unlike every webhook-sourced product,
            # where product.source_product_id already *is* a real
            # Shopify product ID. create_product makes a brand-new one;
            # publish_product (the `else` below) only ever updates an
            # existing one. `image_urls`/`image_alt_texts` were already
            # computed above, before the quality filter ran.
            shopify_product_id = await publisher.create_product(
                title=product.title,
                bullet_points=product.bullet_points,
                seo_search_terms=product.seo_search_terms,
                listed_price=listed_price,
                cost=product.raw_cost,
                category=product.category,
                image_urls=image_urls,
                meta_title=product.meta_title,
                meta_description=product.meta_description,
                image_alt_texts=image_alt_texts,
                faqs=product.faqs,
                inventory_quantity=inventory_quantity,
                source_url=product.source_url,
            )
        else:
            shopify_product_id = await publisher.publish_product(
                shopify_product_id=product.source_product_id,
                title=product.title,
                bullet_points=product.bullet_points,
                seo_search_terms=product.seo_search_terms,
                listed_price=listed_price,
                cost=product.raw_cost,
                category=product.category,
                meta_title=product.meta_title,
                meta_description=product.meta_description,
                image_alt_texts=image_alt_texts,
                faqs=product.faqs,
                inventory_quantity=inventory_quantity,
            )
    except ShopifyAdminError as exc:
        await product_repo.mark_enrichment_failed(session, product, error=f"publish failed: {exc}")
        logger.error("product_id=%s publish failed: %s", product_id, exc)
        return

    await product_repo.mark_published(session, product, shopify_product_id=shopify_product_id)
    logger.info("product_id=%s published to Shopify as %s", product_id, shopify_product_id)

    # Day 18: generate ad copy for the now-live product. Imported here
    # (not at module scope) for the same reason as the webhook handlers'
    # lazy task imports -- no Celery broker required at import time.
    from app.tasks.ad_copy_tasks import generate_ad_copy_for_product

    generate_ad_copy_for_product.delay(product.id)

    # 3D Model Generation Engine: enqueued unconditionally when a product
    # has at least one image -- same "always enqueue, let the task decide
    # whether it should really do anything" pattern as ad copy above.
    # Runs fully async (Celery), so a slow/queued GPU generation never
    # blocks publishing itself. `image_urls[0]` is this pipeline's own
    # notion of "the best available image": the AI-generated professional
    # photo when one was generated above (discovery products), otherwise
    # the source's first real photo -- see this function's own docstring
    # for why generation runs before the quality filter, which is what
    # guarantees `image_urls` reflects the actual chosen best image by
    # the time we get here. The `if image_urls` guard below is
    # defensive, not something the normal pipeline can actually hit:
    # check_listing_quality (see quality.passed above) already requires
    # at least one non-empty image URL to reach this point at all.
    if image_urls:
        from app.tasks.three_d_generation_tasks import generate_three_d_model_for_product

        generate_three_d_model_for_product.delay(product.id, source_image_url=image_urls[0])

        # Video Generation Engine: same "always enqueue, let the task
        # decide" pattern, running alongside (not instead of) 3D
        # generation -- both are independent Celery tasks. Unlike 3D
        # generation (which only ever anchors on one image),
        # SlideshowVideoProvider (the default, zero-GPU provider) uses
        # up to several images for an actual image-1 -> image-2 ->
        # image-3 slideshow -- the full `image_urls` list is passed
        # through, and the provider itself caps how many it actually
        # uses (VIDEO_SLIDESHOW_MAX_IMAGES).
        from app.tasks.video_generation_tasks import generate_product_video_for_product

        generate_product_video_for_product.delay(
            product.id, source_image_urls=image_urls, product_title=product.title or product.raw_title
        )

    # AI-Powered Shopify Category Metafields: same "always enqueue,
    # runs fully in the background" pattern as 3D/video above -- fills
    # Color/Pattern/Material/etc. via app/tasks/attribute_inference_tasks.py.
    # Never gates publish (the user's explicit ask -- the product is
    # already live by the time this runs); a low-confidence attribute
    # just sits in the review queue as supplementary catch-up enrichment.
    from app.tasks.attribute_inference_tasks import infer_product_attributes_for_product

    infer_product_attributes_for_product.delay(product.id)


async def _run_pipeline(
    session: AsyncSession, product_id: int, *, settings: Settings, redis_client: Redis
) -> None:
    product = await product_repo.get_by_id(session, product_id)
    if product is None:
        logger.error("process_product_created: product_id=%s not found", product_id)
        return

    if product.status != ProductStatus.PENDING_ENRICHMENT:
        # Idempotency guard, same shape as courier_tasks._generate_waybill_async's
        # `waybill_number is not None` check: a duplicate enqueue for a
        # product that's already been fully processed (or is mid-flight
        # under a different task message) must not re-call the AI provider and
        # re-run publish. Found necessary once this session's Day 7
        # requeue-stale-enrichment sweep was added -- a product still
        # sitting unstarted in a worker backlog for longer than the
        # sweep's grace period would otherwise get a second `.delay()`
        # for the same product_id, and nothing before this guard existed
        # to stop the second invocation from re-enriching/re-publishing.
        logger.info(
            "process_product_created: product_id=%s is %s, not pending_enrichment -- skipping duplicate run",
            product_id,
            product.status.value,
        )
        return

    await product_repo.record_enrichment_attempt(session, product)
    if product.enrichment_attempts > settings.enrichment_max_attempts:
        await product_repo.mark_enrichment_failed(session, product, error="exceeded max enrichment attempts")
        logger.error("product_id=%s exhausted enrichment retries", product_id)
        return

    try:
        enriched = await enrich_product(product, redis_client=redis_client, settings=settings)
    except AISpendCapExceeded as exc:
        raise _TransientPipelineError(str(exc), countdown=SPEND_CAP_RETRY_COUNTDOWN_SECONDS) from exc
    except (EnrichmentRefused, EnrichmentValidationError) as exc:
        await product_repo.mark_enrichment_failed(session, product, error=str(exc))
        logger.error("product_id=%s enrichment permanently failed: %s", product_id, exc)
        return
    except EnrichmentError as exc:
        # Transient (rate limit, connection, 5xx, missing credential) -- worth a Celery-level retry.
        raise _TransientPipelineError(str(exc), countdown=30) from exc

    await product_repo.apply_enrichment(
        session,
        product,
        title=enriched.title,
        bullet_points=enriched.bullet_points,
        seo_search_terms=enriched.seo_search_terms,
        requires_full_review=enriched.requires_full_review,
        meta_title=enriched.meta_title,
        meta_description=enriched.meta_description,
        image_alt_texts=enriched.image_alt_texts,
        faqs=[faq.model_dump() for faq in enriched.faqs],
    )

    await _quality_price_review_and_publish(
        session, product, product_id=product_id, settings=settings, redis_client=redis_client
    )


async def resume_reviewed_product_async(product_id: int) -> str:
    """
    Day 8 [HIGH]: resumes a product a human has just approved out of the
    review queue (regulated-category hold or the sampling hold) --
    called by scripts/approve_reviewed_product.py, not a Celery task
    (a rare, manually-triggered action, same reasoning as
    scripts/process_data_subject_request.py). Sets `reviewed_at`, then
    re-enters the pipeline from *after* enrichment, since the product
    was already enriched before being held -- never re-calls the AI provider.

    Returns a short human-readable status string for the CLI to print.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                product = await product_repo.get_by_id(session, product_id)
                if product is None:
                    return f"product_id={product_id} not found"

                if product.status != ProductStatus.DRAFT:
                    return (
                        f"product_id={product_id} is not held for review "
                        f"(status={product.status.value}) -- nothing to resume"
                    )

                if product.title is None:
                    return f"product_id={product_id} has no enrichment output yet -- nothing to resume"

                await product_repo.mark_reviewed(session, product)
                await _quality_price_review_and_publish(
                    session, product, product_id=product_id, settings=settings, redis_client=redis_client
                )
                return f"product_id={product_id} approved and resumed (see logs for the outcome)"
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def reject_reviewed_product_async(product_id: int, *, reason: str) -> str:
    """
    Day 8 [HIGH]: the other real outcome of a human review besides
    approval -- a held listing a human decides is genuinely bad (wrong
    claim, inappropriate content, whatever the reviewer caught) needs a
    terminal "no" too, not just a path to "yes". Reuses
    product_repo.mark_deleted (already built, already tested) rather
    than inventing a new terminal state -- a rejected listing and a
    quality-filter-deleted one both mean the same thing operationally:
    this product never goes live. No Shopify/Redis/AI-provider involvement
    needed for this one, unlike the approve path.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                product = await product_repo.get_by_id(session, product_id)
                if product is None:
                    return f"product_id={product_id} not found"

                if product.status != ProductStatus.DRAFT:
                    return (
                        f"product_id={product_id} is not held for review "
                        f"(status={product.status.value}) -- nothing to reject"
                    )

                await product_repo.mark_deleted(session, product, reason=f"rejected in human review: {reason}")
                return f"product_id={product_id} rejected: {reason}"
            finally:
                await session.commit()
    finally:
        await engine.dispose()


async def _process_product_created_async(product_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                await _run_pipeline(session, product_id, settings=settings, redis_client=redis_client)
            finally:
                # AsyncSession's context manager does NOT commit on a clean
                # exit -- it only closes the session, which rolls back any
                # flushed-but-uncommitted work. Every repository call above
                # uses flush() (not commit()), by design, so a single commit
                # here is required to make any of it durable. This runs on
                # every exit path out of _run_pipeline, including when
                # _TransientPipelineError propagates for a Celery retry, so
                # state like the enrichment_attempts counter still persists
                # across retries instead of resetting to 0 every time.
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


@celery_app.task(bind=True, max_retries=8)
def process_product_created(self, product_id: int) -> None:
    try:
        asyncio.run(_process_product_created_async(product_id))
    except _TransientPipelineError as exc:
        raise self.retry(exc=exc, countdown=exc.countdown)


async def _requeue_stale_pending_enrichment_products_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(
                    minutes=settings.enrichment_requeue_stale_after_minutes
                )
                stale = await product_repo.list_never_attempted_pending_enrichment(session, older_than=cutoff)
            finally:
                await session.commit()
    finally:
        await engine.dispose()

    for product in stale:
        process_product_created.delay(product.id)

    return len(stale)


@celery_app.task
def requeue_stale_pending_enrichment_products() -> int:
    """
    Day 7 [CRITICAL]-adjacent: a scheduled sweep (see beat_schedule in
    app/core/celery_app.py) for the "lost enqueue" gap --
    process_product_created.delay(product_id) is called from the same
    webhook request that commits the product's PENDING_ENRICHMENT row; if
    that .delay() call or the broker drops the message before Celery ever
    sees it, the product would otherwise sit stuck forever with no
    automated retry and no visibility. See
    product_repo.list_never_attempted_pending_enrichment for why
    enrichment_attempts == 0 is what makes this safe to auto-requeue
    without racing a product that's legitimately still retrying.
    """
    requeued = asyncio.run(_requeue_stale_pending_enrichment_products_async())
    if requeued:
        logger.warning("requeued %d stale pending-enrichment product(s) with a lost/never-run task", requeued)
    return requeued
