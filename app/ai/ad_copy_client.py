"""
Day 18: AI-generated ad headline/body, plus the automatic rewrite loop that
fires when app.services.ad_copy_filter catches a restricted term. Same
shape as app/ai/enrichment_client.py -- structured output via the
configured AIProvider (app/integrations/ai/), spend checked before and
recorded after every call against the same shared daily cap in
app/ai/spend_tracker.py (ad copy generation and product enrichment draw
from one total AI spend limit, not separate per-feature caps).
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
from app.integrations.ai.base import AIProviderError, get_ai_provider
from app.models.product import Product

logger = logging.getLogger("ai.ad_copy")

GENERATE_SYSTEM_PROMPT = """You are a direct-response ad copywriter for a Shopify dropshipping store.

Write a short ad headline and a 1-2 sentence ad body for the product \
described. Be persuasive but never make health, medical, or efficacy \
claims that aren't directly supported by the product description. Avoid \
engagement-bait phrasing ("click here", "you won't believe") and avoid \
directly calling out the viewer's personal characteristics or \
appearance."""

REWRITE_SYSTEM_PROMPT = """You are a direct-response ad copywriter fixing ad copy that was \
flagged by an ad-platform compliance filter.

You will be given the previous headline/body and the specific restricted \
term it contained. Rewrite both to preserve the same persuasive intent \
and the same core product benefit, but remove every instance of the \
restricted term and anything with the same meaning -- do not just \
rephrase around it while keeping an equivalent claim."""


class AdCopyError(Exception):
    """Base for all ad-copy generation failures the caller should catch and route to a failure state."""


class AdCopyRefused(AdCopyError):
    """The AI provider's safety classifiers declined the request."""

    def __init__(self, category: str | None):
        self.category = category
        super().__init__(f"AI provider refused the ad copy request (category={category})")


class AdCopyDraft(BaseModel):
    model_config = {"extra": "forbid"}

    headline: str = Field(min_length=5, max_length=100)
    body: str = Field(min_length=10, max_length=300)


async def _call_ai_provider(
    *, system_prompt: str, user_prompt: str, redis_client: Redis, settings: Settings
) -> AdCopyDraft:
    if not settings.gemini_api_key:
        raise AdCopyError("GEMINI_API_KEY is not configured")

    await assert_within_spend_cap(redis_client, settings)

    provider = get_ai_provider(settings)
    try:
        result = await provider.generate_structured(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_schema=AdCopyDraft,
            max_tokens=500,
        )
    except AIProviderError as exc:
        raise AdCopyError(str(exc)) from exc

    cost = estimate_cost_usd(input_tokens=result.input_tokens, output_tokens=result.output_tokens, settings=settings)
    await record_spend(redis_client, cost)

    if result.refused:
        logger.warning("AI provider refused ad copy request category=%s", result.refusal_reason)
        raise AdCopyRefused(result.refusal_reason)

    assert isinstance(result.parsed, AdCopyDraft)
    return result.parsed


async def generate_ad_copy(product: Product, *, redis_client: Redis, settings: Settings) -> AdCopyDraft:
    user_prompt = (
        f"Product title: {product.title or product.raw_title}\n"
        f"Bullet points: {', '.join(product.bullet_points or [])}\n\n"
        "Write the ad headline and body."
    )
    return await _call_ai_provider(
        system_prompt=GENERATE_SYSTEM_PROMPT, user_prompt=user_prompt, redis_client=redis_client, settings=settings
    )


async def rewrite_ad_copy(
    *,
    previous_headline: str,
    previous_body: str,
    violated_keyword: str,
    redis_client: Redis,
    settings: Settings,
) -> AdCopyDraft:
    user_prompt = (
        f"Previous headline: {previous_headline}\n"
        f"Previous body: {previous_body}\n"
        f"Restricted term found: \"{violated_keyword}\"\n\n"
        "Rewrite the headline and body to remove this term and its meaning."
    )
    return await _call_ai_provider(
        system_prompt=REWRITE_SYSTEM_PROMPT, user_prompt=user_prompt, redis_client=redis_client, settings=settings
    )


__all__ = ["AdCopyError", "AdCopyRefused", "AdCopyDraft", "generate_ad_copy", "rewrite_ad_copy"]
