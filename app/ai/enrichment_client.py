"""
Day 8: Multi-Lingual AI Enrichment via the real Anthropic Claude SDK.

Claude only ever produces title/bullet_points/seo_search_terms -- everything
else on the listing (source_product_id, market, category) is data we already
know and must not let the model invent or overwrite. `ClaudeEnrichmentDraft`
is the narrow structured-output contract Claude is constrained to; the
result is then folded into the full `EnrichedListing` schema (app/schemas/
enrichment.py), which re-validates everything (unique/non-blank bullets,
title length, etc.) as defense in depth -- a schema-conformant draft from
Claude still goes through the same gate a hand-built one would.

Spend is checked *before* every call and recorded *after* every call,
against the Day 8 [CRITICAL] hard daily cap in app/ai/spend_tracker.py --
never call the API without the pre-check, and never skip recording spend
just because the call ended in a refusal (Anthropic may still bill partial
usage on some stop reasons; recording is unconditional on any billed usage).
"""
from __future__ import annotations

import logging

import anthropic
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
from app.models.product import Product
from app.schemas.enrichment import EnrichedListing, FaqItem, MarketLocale, requires_full_review

logger = logging.getLogger("ai.enrichment")

SYSTEM_PROMPT = """You are a product listing copywriter for a dual-market Shopify store.

For the Pakistan domestic market, write in a natural Roman Urdu/English mix, \
the way local e-commerce listings actually read on Daraz/Instagram -- not a \
literal translation. For the international market, write clean, natural \
marketing English.

Never invent product capabilities, certifications, or claims that aren't \
supported by the supplier's raw title/description you're given. If the raw \
input is too sparse to write confident bullet points, use the raw \
description content directly rather than fabricating specifics."""


class EnrichmentError(Exception):
    """Base for all enrichment failures the pipeline should catch and route to a failure state."""


class EnrichmentRefused(EnrichmentError):
    """Claude's safety classifiers declined the request (stop_reason == 'refusal')."""

    def __init__(self, category: str | None):
        self.category = category
        super().__init__(f"Claude refused the enrichment request (category={category})")


class EnrichmentValidationError(EnrichmentError):
    """Claude's structured output didn't survive re-validation against EnrichedListing."""


class ClaudeEnrichmentDraft(BaseModel):
    """Narrow structured-output contract -- only what Claude is allowed to generate."""

    model_config = {"extra": "forbid"}

    title: str = Field(min_length=10, max_length=255)
    bullet_points: list[str] = Field(min_length=3, max_length=6)
    seo_search_terms: list[str] = Field(min_length=3, max_length=15)
    # Module 4 (AI creative -- content extension): see EnrichedListing's
    # docstring comment for why these are required, not optional.
    meta_title: str = Field(min_length=10, max_length=70)
    meta_description: str = Field(min_length=50, max_length=160)
    image_alt_texts: list[str] = Field(min_length=1, max_length=10)
    faqs: list[FaqItem] = Field(min_length=2, max_length=6)


def _build_user_prompt(product: Product) -> str:
    locale_instruction = (
        "Target market: Pakistan domestic (Roman Urdu/English mix)."
        if product.market == MarketLocale.PAKISTAN_DOMESTIC
        else "Target market: international (clean English)."
    )
    image_count = max(len(product.raw_image_urls), 1)
    return (
        f"{locale_instruction}\n"
        f"Category: {product.category.value}\n"
        f"Supplier raw title: {product.raw_title}\n"
        f"Supplier raw description: {product.raw_description or '(none provided)'}\n"
        f"Number of product images: {image_count}\n\n"
        "Write a new title, 3-6 bullet points, 3-15 SEO search terms, an SEO "
        "meta_title (max 70 chars), an SEO meta_description (max 160 chars), "
        f"exactly {image_count} descriptive image_alt_texts (one per image, "
        "in image order), and 2-6 FAQs (question + answer) a real customer "
        "would plausibly ask about this product, for this listing."
    )


async def enrich_product(
    product: Product,
    *,
    redis_client: Redis,
    settings: Settings,
) -> EnrichedListing:
    if not settings.anthropic_api_key:
        raise EnrichmentError("ANTHROPIC_API_KEY is not configured")

    await assert_within_spend_cap(redis_client, settings)

    async with anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key) as client:
        try:
            response = await client.messages.parse(
                model=settings.claude_model,
                max_tokens=2000,
                thinking={"type": "disabled"},
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": _build_user_prompt(product)}],
                output_format=ClaudeEnrichmentDraft,
            )
        except anthropic.RateLimitError as exc:
            raise EnrichmentError(f"Claude rate limited: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise EnrichmentError(f"Claude connection error: {exc}") from exc
        except anthropic.APIStatusError as exc:
            raise EnrichmentError(f"Claude API error ({exc.status_code}): {exc.message}") from exc

    usage = response.usage
    cost = estimate_cost_usd(
        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, settings=settings
    )
    await record_spend(redis_client, cost)

    if response.stop_reason == "refusal":
        category = response.stop_details.category if response.stop_details else None
        logger.warning("Claude refused enrichment for product_id=%s category=%s", product.id, category)
        raise EnrichmentRefused(category)

    draft = response.parsed_output

    try:
        return EnrichedListing(
            source_product_id=product.source_product_id,
            market=product.market,
            category=product.category,
            title=draft.title,
            bullet_points=draft.bullet_points,
            seo_search_terms=draft.seo_search_terms,
            meta_title=draft.meta_title,
            meta_description=draft.meta_description,
            image_alt_texts=draft.image_alt_texts,
            faqs=draft.faqs,
        )
    except ValidationError as exc:
        raise EnrichmentValidationError(str(exc)) from exc


__all__ = [
    "EnrichmentError",
    "EnrichmentRefused",
    "EnrichmentValidationError",
    "enrich_product",
    "requires_full_review",
]
