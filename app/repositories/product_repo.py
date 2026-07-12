"""
Day 7-10: persistence for the product enrichment/pricing/publish pipeline.

Every function takes an already-open AsyncSession rather than opening its
own -- the caller (a FastAPI request handler or a Celery task's async
entrypoint) owns the session lifetime and commit/rollback boundary. This
keeps the repository layer testable against any session (including a
transaction-per-test rollback fixture) without it knowing which context
it's running in.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product, ProductStatus, SupplierSource
from app.schemas.enrichment import MarketLocale, ProductCategory


async def upsert_ingested_product(
    session: AsyncSession,
    *,
    source_product_id: str,
    market: MarketLocale,
    category: ProductCategory,
    raw_cost: Decimal,
    currency: str,
    raw_image_urls: list[str],
    raw_title: str,
    raw_description: str | None = None,
) -> Product:
    """
    Day 7: called from the product-created webhook. Idempotent on
    `source_product_id` -- a redelivered webhook (should already be caught
    by the Redis idempotency guard, but belt-and-suspenders) updates the
    same row instead of violating the unique constraint or creating a
    duplicate product.

    Uses Postgres `INSERT ... ON CONFLICT DO UPDATE` rather than
    select-then-insert-or-update: the latter is a check-then-act race
    between two concurrent webhook deliveries for the same product.
    """
    stmt = (
        pg_insert(Product)
        .values(
            source_product_id=source_product_id,
            market=market,
            category=category,
            status=ProductStatus.PENDING_ENRICHMENT,
            raw_cost=raw_cost,
            currency=currency,
            raw_image_urls=raw_image_urls,
            raw_title=raw_title,
            raw_description=raw_description,
        )
        .on_conflict_do_update(
            index_elements=[Product.source_product_id],
            set_={
                "raw_cost": raw_cost,
                "currency": currency,
                "raw_image_urls": raw_image_urls,
                "raw_title": raw_title,
                "raw_description": raw_description,
            },
        )
        .returning(Product)
    )
    # populate_existing=True: without it, a second upsert against a
    # source_product_id whose row is already in this session's identity
    # map (e.g. a prior call in the same session/request) returns the
    # *already-loaded* Python object unchanged instead of refreshing it
    # from the just-updated row -- an ORM-enabled INSERT...RETURNING only
    # populates attributes on objects it's loading for the first time.
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    await session.flush()
    return result.scalar_one()


async def create_discovered_product(
    session: AsyncSession,
    *,
    source_product_id: str,
    market: MarketLocale,
    category: ProductCategory,
    raw_cost: Decimal,
    currency: str,
    raw_image_urls: list[str],
    raw_title: str,
    origin: str,
    raw_description: str | None = None,
    source_url: str | None = None,
) -> Product:
    """
    Module 1 (autonomous product discovery): same idempotent
    ON-CONFLICT-DO-UPDATE shape as upsert_ingested_product (a discovery
    sweep re-finding the same candidate across runs updates the same row
    rather than duplicating it) -- distinct in setting
    needs_shopify_product_creation=True, since a discovered candidate
    doesn't exist on Shopify at all yet, unlike a webhook-sourced
    product (where AutoDS already created it there). `source_url` --
    a real link back to the original supplier/marketplace listing, when
    the discovery provider found one (see DiscoveredProductCandidate's
    own docstring for why most providers still report None here).
    """
    stmt = (
        pg_insert(Product)
        .values(
            source_product_id=source_product_id,
            market=market,
            category=category,
            status=ProductStatus.PENDING_ENRICHMENT,
            raw_cost=raw_cost,
            currency=currency,
            raw_image_urls=raw_image_urls,
            raw_title=raw_title,
            raw_description=raw_description,
            origin=origin,
            needs_shopify_product_creation=True,
            source_url=source_url,
        )
        .on_conflict_do_update(
            index_elements=[Product.source_product_id],
            set_={
                "raw_cost": raw_cost,
                "currency": currency,
                "raw_image_urls": raw_image_urls,
                "raw_title": raw_title,
                "raw_description": raw_description,
                "source_url": source_url,
            },
        )
        .returning(Product)
    )
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    await session.flush()
    return result.scalar_one()


async def get_by_id(session: AsyncSession, product_id: int) -> Product | None:
    return await session.get(Product, product_id)


async def get_by_shopify_product_id(session: AsyncSession, shopify_product_id: str) -> Product | None:
    """
    Module 6 extension (supplier order automation): resolves an
    OrderLineItem back to our Product via `shopify_product_id`, not
    `source_product_id`. For a webhook-sourced product the two happen to
    be equal (AutoDS's payload already uses the real Shopify product ID
    as source_product_id -- see upsert_ingested_product's docstring), but
    for a discovery-sourced product they are NOT: `source_product_id` is
    our own synthetic key (e.g. "cjdropshipping:CJ123"), while
    `shopify_product_id` is the real GID Shopify assigned when
    ShopifyPublisher.create_product ran (see mark_published). Since a
    real Shopify order's line item always reports the real Shopify
    product ID, `shopify_product_id` is the only key that correctly
    resolves both cases. (order_line_item_repo's existing cost lookup
    matches on source_product_id instead -- that's a pre-existing,
    unrelated code path for webhook-sourced-only cost resolution, not
    reused or changed here.)
    """
    result = await session.execute(select(Product).where(Product.shopify_product_id == shopify_product_id))
    return result.scalar_one_or_none()


async def mark_enrichment_failed(session: AsyncSession, product: Product, *, error: str) -> None:
    product.status = ProductStatus.ENRICHMENT_FAILED
    product.enrichment_error = error[:2000]
    await session.flush()


async def record_enrichment_attempt(session: AsyncSession, product: Product) -> None:
    product.enrichment_attempts += 1
    await session.flush()


async def apply_enrichment(
    session: AsyncSession,
    product: Product,
    *,
    title: str,
    bullet_points: list[str],
    seo_search_terms: list[str],
    requires_full_review: bool,
    meta_title: str | None = None,
    meta_description: str | None = None,
    image_alt_texts: list[str] | None = None,
    faqs: list[dict] | None = None,
) -> None:
    product.title = title
    product.bullet_points = bullet_points
    product.seo_search_terms = seo_search_terms
    product.requires_full_review = requires_full_review
    product.meta_title = meta_title
    product.meta_description = meta_description
    product.image_alt_texts = image_alt_texts
    product.faqs = faqs
    product.enrichment_error = None
    await session.flush()


async def apply_pricing(session: AsyncSession, product: Product, *, listed_price: Decimal) -> None:
    product.listed_price = listed_price
    await session.flush()


async def mark_deleted(session: AsyncSession, product: Product, *, reason: str) -> None:
    product.status = ProductStatus.DELETED
    product.enrichment_error = reason[:2000]
    await session.flush()


async def mark_pending_review(session: AsyncSession, product: Product) -> None:
    """Day 8 [HIGH]: regulated categories stop here in Draft, awaiting the human review queue."""
    product.status = ProductStatus.DRAFT
    await session.flush()


async def mark_reviewed(session: AsyncSession, product: Product) -> None:
    """
    Day 8 [HIGH]: a human has approved this held listing (regulated-
    category hold or the sampling hold) -- clears the review gate so
    resuming the pipeline (app.tasks.product_pipeline.resume_reviewed_product_async)
    proceeds straight to publish instead of holding it again.
    `reviewed_at` is a String column (not a timestamp) by existing
    design, so this stores an ISO-8601 string.
    """
    product.reviewed_at = datetime.now(timezone.utc).isoformat()
    await session.flush()


async def list_pending_review(session: AsyncSession, *, limit: int = 100) -> list[Product]:
    """
    Day 8 [HIGH]: the actual "queue" half of the human review queue --
    without this, scripts/approve_reviewed_product.py can only approve a
    product a human already happens to know the id of. `DRAFT` is only
    ever set by mark_pending_review (both the regulated-category gate
    and the sampling gate), so filtering on status alone is sufficient
    -- no other code path produces a DRAFT row. Ordered by `id` (oldest
    held first), same reasoning as list_pending_enrichment.
    """
    stmt = select(Product).where(Product.status == ProductStatus.DRAFT).order_by(Product.id).limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def mark_published(session: AsyncSession, product: Product, *, shopify_product_id: str) -> None:
    product.status = ProductStatus.ACTIVE
    product.shopify_product_id = shopify_product_id
    await session.flush()


async def list_pending_enrichment(session: AsyncSession, *, limit: int = 100) -> list[Product]:
    # Ordered by `id` (ascending, oldest first for FIFO), not `created_at`:
    # Postgres's `now()` is transaction time, not per-statement time, so
    # rows created in the same transaction share an identical `created_at`
    # -- the auto-increment id reliably reflects insertion order instead.
    stmt = (
        select(Product)
        .where(Product.status == ProductStatus.PENDING_ENRICHMENT)
        .order_by(Product.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_never_attempted_pending_enrichment(
    session: AsyncSession, *, older_than: datetime, limit: int = 500
) -> list[Product]:
    """
    Day 7 [CRITICAL]-adjacent recovery query: a product's row commits with
    PENDING_ENRICHMENT in the same request that calls
    process_product_created.delay(product_id) -- if that enqueue (or the
    broker) drops the message before Celery ever picks it up, the product
    sits in PENDING_ENRICHMENT forever with no automated retry, since
    Celery's own retry logic never starts if the task is never received.

    `enrichment_attempts == 0` is what makes this safe to sweep and
    re-enqueue automatically: `process_pipeline._run_pipeline` increments
    and commits this counter before any transient-error retry path runs,
    so a product legitimately mid-retry (e.g. waiting out an AI
    spend-cap reset, which can take up to ~24h) always has
    enrichment_attempts >= 1 and is correctly left alone here -- only a
    product whose task was never attempted even once matches.
    """
    stmt = (
        select(Product)
        .where(
            Product.status == ProductStatus.PENDING_ENRICHMENT,
            Product.enrichment_attempts == 0,
            Product.created_at < older_than,
        )
        .order_by(Product.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_active_products_for_sync(session: AsyncSession, *, limit: int = 500) -> list[Product]:
    """
    Day 11: only ACTIVE products with a Shopify id are in scope for the
    inventory sync daemon -- a product still pending enrichment/review
    has no storefront listing yet for a supplier cost/stock change to
    affect. Ordered by `id` for a stable, deterministic poll order across
    daemon runs (oldest-onboarded products synced first).
    """
    stmt = (
        select(Product)
        .where(Product.status == ProductStatus.ACTIVE, Product.shopify_product_id.is_not(None))
        .order_by(Product.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_active_discovery_products(session: AsyncSession, *, limit: int = 500) -> list[Product]:
    """
    Module 1 extension (post-publish lifecycle review): only discovery-
    sourced ACTIVE products with a real Shopify id are ever candidates
    for auto-deactivation -- AutoDS/webhook-sourced products
    (origin="shopify_webhook") are never touched by this, the same
    "discovery only changes how the row is created, AutoDS's own
    products are untouched" boundary Module 1 has kept everywhere else.
    Ordered by `id` for a stable, deterministic review order across runs.
    """
    stmt = (
        select(Product)
        .where(
            Product.status == ProductStatus.ACTIVE,
            Product.shopify_product_id.is_not(None),
            Product.origin.like("discovery:%"),
        )
        .order_by(Product.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def mark_deactivated_underperforming(session: AsyncSession, product: Product, *, reason: str) -> None:
    """
    Module 1 extension (post-publish lifecycle review): reuses Day 11's
    existing DRAFT-status convention for "off the storefront" (same
    `set_availability` mutation on the Shopify side) rather than a new
    status -- `deactivated_reason` is what distinguishes this from Day
    11's transient out-of-stock DRAFT toggle, which never sets it.
    """
    product.status = ProductStatus.DRAFT
    product.deactivated_reason = reason[:500]
    await session.flush()


async def apply_inventory_sync(
    session: AsyncSession,
    product: Product,
    *,
    new_raw_cost: Decimal,
    new_listed_price: Decimal | None,
    is_in_stock: bool,
    stock_quantity: int,
    synced_at: datetime,
) -> None:
    """
    Day 11: persists a successful sync cycle's result. `new_listed_price`
    of `None` (product has no price yet) leaves `listed_price` untouched
    rather than writing `None` over an existing value. Resets the
    consecutive-failure counter -- any success, even after prior
    failures, means the current supplier is reachable again.
    """
    product.raw_cost = new_raw_cost
    if new_listed_price is not None:
        product.listed_price = new_listed_price
    product.is_in_stock = is_in_stock
    product.supplier_stock_quantity = stock_quantity
    product.last_inventory_synced_at = synced_at
    product.inventory_sync_consecutive_failures = 0
    await session.flush()


async def record_inventory_sync_failure(session: AsyncSession, product: Product) -> int:
    """
    Day 25 failover drill: an atomic SQL increment, not a read-then-write
    on the ORM attribute. Two genuinely concurrent executions of the
    same at-least-once Celery task (e.g. a redelivery racing the
    original invocation before it finishes) would otherwise both read
    the same starting count and each write back count+1, silently
    losing one of the two increments. Returns the new count and updates
    the in-memory `product` object to match, since an UPDATE issued
    through Core doesn't automatically refresh an already-loaded ORM
    attribute the way flush() does for attribute writes.
    """
    stmt = (
        update(Product)
        .where(Product.id == product.id)
        .values(inventory_sync_consecutive_failures=Product.inventory_sync_consecutive_failures + 1)
        .returning(Product.inventory_sync_consecutive_failures)
    )
    result = await session.execute(stmt)
    new_count = result.scalar_one()
    product.inventory_sync_consecutive_failures = new_count
    await session.flush()
    return new_count


async def save_three_d_model(
    session: AsyncSession, product: Product, *, model_url: str, source_image_url: str, generated_at: datetime
) -> None:
    """
    3D Model Generation Engine: records a successfully generated-and-
    attached GLB. `source_image_url` is what
    app.tasks.three_d_generation_tasks compares against on a later
    publish/resume to decide whether to reuse this model (same image) or
    regenerate (image changed) -- see that task's own docstring.
    """
    product.three_d_model_url = model_url
    product.three_d_model_source_image_url = source_image_url
    product.three_d_model_generated_at = generated_at
    await session.flush()


async def save_product_video(
    session: AsyncSession, product: Product, *, video_url: str, source_image_url: str, generated_at: datetime
) -> None:
    """
    Video Generation Engine: same shape as save_three_d_model -- records
    a successfully generated-and-attached product video, keyed for reuse
    against the source image it was generated from.
    """
    product.product_video_url = video_url
    product.product_video_source_image_url = source_image_url
    product.product_video_generated_at = generated_at
    await session.flush()


async def set_supplier_source(session: AsyncSession, product: Product, *, source: SupplierSource) -> None:
    """Day 11: flips a product to the backup supplier after too many consecutive primary-source failures."""
    product.supplier_source = source
    product.inventory_sync_consecutive_failures = 0
    await session.flush()
