"""
AI-Powered Shopify Category Metafields: fills in Color/Pattern/Material/
Target gender/Age group/Safety certifications/Care instructions for an
already-published product, entirely in the background -- same "always
enqueue right after publish, never block publishing itself" pattern as
app/tasks/three_d_generation_tasks.py and video_generation_tasks.py.

Priority order (user's explicit spec):
  1. Supplier-provided data (AttributeSource.SUPPLIER) -- always wins,
     never overwritten. No real supplier integration populates this yet
     (see app/integrations/trend_providers.py's own module docstring),
     so in practice today every row this task writes is AI-sourced --
     but the check below is real, not decorative, and activates the
     instant a real supplier attribute shows up on `product`.
  2. AI inference (app/ai/attribute_inference_client.py), confidence-
     gated at `Settings.metafield_ai_confidence_threshold` (default
     0.90): >= threshold writes straight to Shopify and to the audit
     row (`written_to_shopify=True`); below threshold, the row is still
     recorded (visible on the dashboard / review queue) but nothing is
     sent to Shopify (`requires_human_review` per
     `Settings.metafield_low_confidence_action`).
  3. Neither source clears the bar -> leave blank entirely, no row at
     all for that attribute (never fabricate).

Regulated categories (Health/Beauty/Electronics, see
app.schemas.enrichment.REGULATED_CATEGORIES) get one extra rule on top
of the confidence gate: `safety_certifications` never auto-writes to
Shopify regardless of confidence -- it always routes to human review,
mirroring the existing regulated-category 100%-human-review gate in
product_pipeline.py. A wrong certification claim on a regulated product
is a real compliance risk a 0.95 confidence score doesn't buy down.

Per the user's explicit instruction: this task does NOT gate the
product's own publish state on attribute review -- the product is
already live by the time this runs. A low-confidence attribute sits in
the review queue (scripts/review_product_attributes.py) as a
supplementary, catch-up enrichment, not a publish blocker.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import redis.asyncio as redis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.ai.attribute_inference_client import (
    AttributeInferenceDraft,
    AttributeInferenceError,
    AttributeInferenceRefused,
    infer_product_attributes,
)
from app.ai.spend_tracker import AISpendCapExceeded
from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.models.product_attribute import AttributeSource, AttributeWritePath
from app.repositories import product_attribute_repo, product_repo
from app.schemas.enrichment import REGULATED_CATEGORIES

logger = logging.getLogger("tasks.attribute_inference")

RETRY_BASE_DELAY_SECONDS = 30
RETRY_MAX_DELAY_SECONDS = 3600
MAX_RETRIES = 5

# The user's spec's own example list, minus the ones AttributeInferenceDraft
# doesn't cover yet (Size, Capacity, Compatibility, Ingredients, Battery,
# Voltage, Weight, Dimensions) -- see attribute_inference_client.py's own
# docstring for why the set is deliberately fixed and small.
_SUPPLIER_ATTRIBUTE_KEYS = (
    "color",
    "pattern",
    "material",
    "target_gender",
    "age_group",
    "safety_certifications",
    "care_instructions",
)


class _TransientAttributeInferenceError(Exception):
    """Wraps a retryable inference/Shopify-write failure for Celery's self.retry()."""


def _compute_retry_countdown(retries: int) -> int:
    return min(RETRY_BASE_DELAY_SECONDS * (2**retries), RETRY_MAX_DELAY_SECONDS)


async def _infer_attributes_async(product_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                await _infer_and_write(session, product_id, settings=settings, redis_client=redis_client)
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def _fetch_valid_color_pattern_names(
    settings: Settings, redis_client: Redis
) -> tuple[list[str], list[str]]:
    """
    Grounds the AI's color/pattern inference in Shopify's real allowed
    taxonomy values (rather than letting it invent a plausible-sounding
    name) -- real, live-caught finding: an ungrounded inference for a
    "sunset projection lamp" returned `color="Sunset (Warm Orange/Red)"`,
    describing the lamp's *light effect*, not its own physical color --
    a name that could never match a real Shopify Color value, so it
    silently fell back to a custom metafield instead of the true
    Category metafield the user was looking at. Best-effort: any failure
    here (a transient Shopify API hiccup) must not block the rest of
    inference, so this just returns empty lists and lets the AI infer
    unconstrained (still filtered by attach_category_metafields's own
    real-value check downstream) rather than raising.
    """
    try:
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        async with httpx.AsyncClient() as client:
            taxonomy_values = await publisher._fetch_taxonomy_choice_values(client)
    except ShopifyAdminError as exc:
        logger.warning("infer_product_attributes: could not fetch real taxonomy color/pattern values: %s", exc)
        return [], []

    colors = [name.title() for name in taxonomy_values.get("Color", {})]
    patterns = [name.title() for name in taxonomy_values.get("Pattern", {})]
    return colors, patterns


def _supplier_provided_attributes(product) -> dict[str, str]:
    """
    Priority 1: real supplier data, read straight off the product row.
    Today `product.supplier_attributes` is always empty/None (no live
    supplier integration returns structured attributes yet -- see this
    module's own docstring) -- this reads whatever's actually there
    rather than assuming it's empty, so the day a real supplier populates
    it, this activates with no code change here.
    """
    raw = getattr(product, "supplier_attributes", None) or {}
    return {key: str(raw[key]) for key in _SUPPLIER_ATTRIBUTE_KEYS if raw.get(key)}


async def _infer_and_write(session: AsyncSession, product_id: int, *, settings: Settings, redis_client: Redis) -> None:
    if not settings.metafield_ai_inference_enabled:
        logger.info("infer_product_attributes: product_id=%s metafield AI inference disabled, skipping", product_id)
        return

    product = await product_repo.get_by_id(session, product_id)
    if product is None:
        logger.error("infer_product_attributes: product_id=%s not found", product_id)
        return

    if product.shopify_product_id is None:
        logger.warning("infer_product_attributes: product_id=%s has no shopify_product_id yet, skipping", product_id)
        return

    existing_rows = await product_attribute_repo.list_by_product(session, product_id)
    already_have = {row.attribute_key for row in existing_rows}
    if already_have.issuperset(_SUPPLIER_ATTRIBUTE_KEYS):
        logger.info("infer_product_attributes: product_id=%s already has every attribute recorded, skipping", product_id)
        return

    supplier_attributes = _supplier_provided_attributes(product)

    draft: AttributeInferenceDraft | None = None
    remaining_keys = [key for key in _SUPPLIER_ATTRIBUTE_KEYS if key not in supplier_attributes and key not in already_have]
    if remaining_keys:
        valid_colors: list[str] = []
        valid_patterns: list[str] = []
        if "color" in remaining_keys or "pattern" in remaining_keys:
            valid_colors, valid_patterns = await _fetch_valid_color_pattern_names(settings, redis_client)
        try:
            draft = await infer_product_attributes(
                product,
                redis_client=redis_client,
                settings=settings,
                valid_colors=valid_colors,
                valid_patterns=valid_patterns,
            )
        except AISpendCapExceeded as exc:
            logger.warning("infer_product_attributes: product_id=%s spend cap hit (will retry): %s", product_id, exc)
            raise _TransientAttributeInferenceError(str(exc)) from exc
        except AttributeInferenceRefused as exc:
            logger.warning("infer_product_attributes: product_id=%s AI refused: %s", product_id, exc)
        except AttributeInferenceError as exc:
            logger.warning("infer_product_attributes: product_id=%s inference failed (will retry): %s", product_id, exc)
            raise _TransientAttributeInferenceError(str(exc)) from exc

    to_write_to_shopify: dict[str, str] = {}
    is_regulated = product.category in REGULATED_CATEGORIES

    for key in _SUPPLIER_ATTRIBUTE_KEYS:
        if key in already_have:
            continue

        if key in supplier_attributes:
            await product_attribute_repo.save_attribute_value(
                session,
                product_id=product_id,
                attribute_key=key,
                value=supplier_attributes[key],
                source=AttributeSource.SUPPLIER,
                write_path=AttributeWritePath.CATEGORY_METAFIELD,
                written_to_shopify=False,
                requires_human_review=False,
            )
            to_write_to_shopify[key] = supplier_attributes[key]
            continue

        if draft is None:
            continue
        inferred = getattr(draft, key)
        if inferred is None:
            continue

        force_human_review = key == "safety_certifications" and is_regulated
        meets_threshold = inferred.confidence >= settings.metafield_ai_confidence_threshold
        requires_review = force_human_review or not meets_threshold
        will_write = meets_threshold and not force_human_review

        await product_attribute_repo.save_attribute_value(
            session,
            product_id=product_id,
            attribute_key=key,
            value=inferred.value,
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CATEGORY_METAFIELD,
            confidence=inferred.confidence,
            ai_model=settings.gemini_model,
            written_to_shopify=False,
            requires_human_review=requires_review and settings.metafield_low_confidence_action == "human_review",
        )
        if will_write:
            to_write_to_shopify[key] = inferred.value
        elif requires_review:
            logger.info(
                "infer_product_attributes: product_id=%s attribute=%s held back (confidence=%.2f, regulated=%s)",
                product_id,
                key,
                inferred.confidence,
                is_regulated,
            )

    if not to_write_to_shopify:
        logger.info("infer_product_attributes: product_id=%s nothing cleared the bar to write", product_id)
        return

    try:
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        write_paths = await publisher.attach_category_metafields(
            shopify_product_id=product.shopify_product_id, attributes=to_write_to_shopify
        )
    except ShopifyAdminError as exc:
        logger.warning("infer_product_attributes: product_id=%s Shopify write failed (will retry): %s", product_id, exc)
        raise _TransientAttributeInferenceError(str(exc)) from exc

    for key in to_write_to_shopify:
        row = await product_attribute_repo.get_by_product_and_key(session, product_id=product_id, attribute_key=key)
        if row is not None:
            row.write_path = (
                AttributeWritePath.CATEGORY_METAFIELD
                if write_paths.get(key) == "category_metafield"
                else AttributeWritePath.CUSTOM_METAFIELD
            )
            await product_attribute_repo.mark_written_to_shopify(session, row)

    logger.info(
        "infer_product_attributes: product_id=%s wrote %d attribute(s) to Shopify: %s",
        product_id,
        len(to_write_to_shopify),
        list(to_write_to_shopify),
    )


@celery_app.task(bind=True, max_retries=MAX_RETRIES)
def infer_product_attributes_for_product(self, product_id: int) -> None:
    try:
        asyncio.run(_infer_attributes_async(product_id))
    except _TransientAttributeInferenceError as exc:
        if self.request.retries >= self.max_retries:
            logger.error(
                "infer_product_attributes: product_id=%s permanently failed after %d retries: %s",
                product_id,
                self.request.retries,
                exc,
            )
            return
        raise self.retry(exc=exc, countdown=_compute_retry_countdown(self.request.retries))
