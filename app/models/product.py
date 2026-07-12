"""
Day 9/10: the product record the publishing pipeline reads/writes.
Reuses MarketLocale/ProductCategory from the enrichment schema (Day 8) as
the single source of truth for those enums rather than redefining them
here — a product's market and category mean the same thing whether
you're looking at the AI enrichment contract or the stored row.
"""
from __future__ import annotations

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, DateTime, Enum as SAEnum, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values
from app.schemas.enrichment import MarketLocale, ProductCategory


class ProductStatus(str, enum.Enum):
    PENDING_ENRICHMENT = "pending_enrichment"  # Day 7: webhook-ingested, not yet AI-enriched
    DRAFT = "draft"
    ACTIVE = "active"
    DELETED = "deleted"  # Day 9 quality filter: missing image / trademarked keyword
    ENRICHMENT_FAILED = "enrichment_failed"  # Day 8: exhausted retries or spend-cap halted


class SupplierSource(str, enum.Enum):
    """
    Day 11: which supplier the inventory sync daemon is currently reading
    price/stock from. Starts PRIMARY (AutoDS) and automatically fails over
    to BACKUP (the Day 3 [HIGH] secondary supplier, e.g. Zendrop/CJ) after
    too many consecutive sync failures against the primary -- see
    app/services/inventory_sync.py's decide_should_failover_to_backup().
    """

    PRIMARY = "primary"
    BACKUP = "backup"


class Product(TimestampMixin, Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_product_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    shopify_product_id: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)

    market: Mapped[MarketLocale] = mapped_column(
        SAEnum(MarketLocale, name="market_locale", values_callable=enum_values)
    )
    category: Mapped[ProductCategory] = mapped_column(
        SAEnum(ProductCategory, name="product_category", values_callable=enum_values)
    )
    status: Mapped[ProductStatus] = mapped_column(
        SAEnum(ProductStatus, name="product_status", values_callable=enum_values),
        default=ProductStatus.PENDING_ENRICHMENT,
    )

    # Module 1 (autonomous product discovery): where this row came from --
    # "shopify_webhook" (Day 7's existing path -- AutoDS already created a
    # real Shopify Draft product before our webhook fires) vs.
    # "discovery:<provider>" (found by app.tasks.product_discovery_tasks,
    # nothing on Shopify yet). Default matches every existing/webhook-
    # sourced row exactly, so this is purely additive.
    origin: Mapped[str] = mapped_column(String(64), default="shopify_webhook")
    # Module 1 extension (post-publish lifecycle review): why this
    # product was set back to DRAFT, when the reason is
    # underperformance rather than Day 11's transient out-of-stock
    # toggle (set_availability doesn't touch this field, so a Day-11
    # restock-driven DRAFT stays NULL here) -- lets a human (or a future
    # dashboard query) tell "temporarily out of stock" apart from
    # "permanently pulled, proved itself not worth selling" even though
    # both currently share the same DRAFT status. See
    # app.tasks.product_lifecycle_tasks.
    deactivated_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # True only for discovery-sourced rows: ShopifyPublisher.publish_product
    # only ever does a productUpdate (it assumes AutoDS already created the
    # Shopify product) -- this flag tells
    # product_pipeline._quality_price_review_and_publish to call the new
    # create_product (productCreate) instead. See app/integrations/
    # shopify_admin.py's create_product docstring for why this couldn't
    # just be "shopify_product_id is None" (that's already None pre-publish
    # in the *existing* flow too).
    needs_shopify_product_creation: Mapped[bool] = mapped_column(default=False)

    # Nullable: these are only populated after Day 8 AI enrichment runs.
    # A row exists from the moment the webhook lands (source_product_id +
    # raw_cost + raw_image_urls), before any of these are known.
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bullet_points: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    seo_search_terms: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    # Module 4 (AI creative -- content extension): AI-generated SEO
    # meta fields, per-image alt text, and FAQ content -- same "nullable
    # until Day 8 enrichment runs" reasoning as the three columns above.
    # Pushed to Shopify's own SEO/image/body fields; no image processing
    # or new storage needed since these attach to the existing
    # raw_image_urls.
    meta_title: Mapped[str | None] = mapped_column(String(70), nullable=True)
    meta_description: Mapped[str | None] = mapped_column(String(160), nullable=True)
    image_alt_texts: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    faqs: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    listed_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)

    raw_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    raw_image_urls: Mapped[list[str]] = mapped_column(JSON, default=list)
    currency: Mapped[str] = mapped_column(String(3))  # ISO 4217: PKR or USD

    # Verbatim supplier/Shopify title + description -- the actual input Day 8
    # enrichment reads from. Everything above (title, bullet_points, ...) is
    # the AI provider's *output*; these are the raw material it works from.
    raw_title: Mapped[str] = mapped_column(String(500), default="")
    raw_description: Mapped[str | None] = mapped_column(Text(), nullable=True)

    requires_full_review: Mapped[bool] = mapped_column(default=False)
    reviewed_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Day 8/10 pipeline observability: why this product isn't live yet --
    # an enrichment failure, a quality-filter deletion, or a publish
    # failure all write here -- and how many enrichment attempts we've
    # made, so the Celery task can cap retries instead of looping forever
    # against a permanently-broken source payload.
    enrichment_error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    enrichment_attempts: Mapped[int] = mapped_column(default=0)

    # Day 11: real-time inventory & price sync daemon state. `is_in_stock`
    # defaults True so products created before this column existed (and
    # any not yet visited by the sync daemon) aren't treated as out of
    # stock by default. `inventory_sync_consecutive_failures` drives the
    # primary -> backup supplier failover decision; reset to 0 on any
    # successful sync.
    is_in_stock: Mapped[bool] = mapped_column(Boolean, default=True)
    supplier_stock_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_inventory_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    inventory_sync_consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    supplier_source: Mapped[SupplierSource] = mapped_column(
        SAEnum(SupplierSource, name="supplier_source", values_callable=enum_values),
        default=SupplierSource.PRIMARY,
    )

    # 3D Model Generation Engine: the attached GLB's public URL (from
    # services/image-to-3d-api) and which source image it was generated
    # from -- app.tasks.three_d_generation_tasks reads
    # three_d_model_source_image_url to decide whether a product already
    # has a model for its *current* best image (skip regeneration) or
    # whether the image changed since the last generation (regenerate).
    # All nullable: most rows predate this feature, and a product with
    # 3D generation disabled/not configured never populates these.
    three_d_model_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    three_d_model_source_image_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    three_d_model_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Video Generation Engine: same shape as the three_d_model_* columns
    # above, applied to app.tasks.video_generation_tasks -- the attached
    # product-showcase clip's public URL, which source image it was
    # generated from (for dedup), and when.
    product_video_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    product_video_source_image_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    product_video_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # A real, dereferenceable link back to the original supplier/
    # marketplace listing a discovery-sourced product was found from --
    # user's explicit ask, found genuinely missing live this session
    # (WebTrendSearchProvider already captured this per-candidate but
    # discarded it after hashing it into source_product_id). Nullable:
    # webhook-sourced (AutoDS) products never had a "discovery" source
    # URL to begin with, and older discovery-sourced rows predate this
    # column. Surfaced to Shopify as a real metafield -- see
    # ShopifyPublisher.create_product's `custom.source_url` metafield.
    source_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
