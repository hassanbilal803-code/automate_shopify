"""
Day 18: Claude-generated ad headline/body, plus the automatic rewrite
loop that fires when app.services.ad_copy_filter catches a restricted
term. Same shape as app/ai/enrichment_client.py -- structured output via
client.messages.parse, spend checked before and recorded after every
call against the same shared daily cap in app/ai/spend_tracker.py (ad
copy generation and product enrichment draw from one total Claude
spend limit, not separate per-feature caps).
"""
from __future__ import annotations

import logging

import anthropic
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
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
    """Claude's safety classifiers declined the request (stop_reason == 'refusal')."""

    def __init__(self, category: str | None):
        self.category = category
        super().__init__(f"Claude refused the ad copy request (category={category})")


class ClaudeAdCopyDraft(BaseModel):
    model_config = {"extra": "forbid"}

    headline: str = Field(min_length=5, max_length=100)
    body: str = Field(min_length=10, max_length=300)


async def _call_claude(
    *, system_prompt: str, user_prompt: str, redis_client: Redis, settings: Settings
) -> ClaudeAdCopyDraft:
    if not settings.anthropic_api_key:
        raise AdCopyError("ANTHROPIC_API_KEY is not configured")

    await assert_within_spend_cap(redis_client, settings)

    async with anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key) as client:
        try:
            response = await client.messages.parse(
                model=settings.claude_model,
                max_tokens=500,
                thinking={"type": "disabled"},
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
                output_format=ClaudeAdCopyDraft,
            )
        except anthropic.RateLimitError as exc:
            raise AdCopyError(f"Claude rate limited: {exc}") from exc
        except anthropic.APIConnectionError as exc:
            raise AdCopyError(f"Claude connection error: {exc}") from exc
        except anthropic.APIStatusError as exc:
            raise AdCopyError(f"Claude API error ({exc.status_code}): {exc.message}") from exc

    usage = response.usage
    cost = estimate_cost_usd(input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, settings=settings)
    await record_spend(redis_client, cost)

    if response.stop_reason == "refusal":
        category = response.stop_details.category if response.stop_details else None
        logger.warning("Claude refused ad copy request category=%s", category)
        raise AdCopyRefused(category)

    return response.parsed_output


async def generate_ad_copy(product: Product, *, redis_client: Redis, settings: Settings) -> ClaudeAdCopyDraft:
    user_prompt = (
        f"Product title: {product.title or product.raw_title}\n"
        f"Bullet points: {', '.join(product.bullet_points or [])}\n\n"
        "Write the ad headline and body."
    )
    return await _call_claude(
        system_prompt=GENERATE_SYSTEM_PROMPT, user_prompt=user_prompt, redis_client=redis_client, settings=settings
    )


async def rewrite_ad_copy(
    *,
    previous_headline: str,
    previous_body: str,
    violated_keyword: str,
    redis_client: Redis,
    settings: Settings,
) -> ClaudeAdCopyDraft:
    user_prompt = (
        f"Previous headline: {previous_headline}\n"
        f"Previous body: {previous_body}\n"
        f"Restricted term found: \"{violated_keyword}\"\n\n"
        "Rewrite the headline and body to remove this term and its meaning."
    )
    return await _call_claude(
        system_prompt=REWRITE_SYSTEM_PROMPT, user_prompt=user_prompt, redis_client=redis_client, settings=settings
    )


__all__ = ["AdCopyError", "AdCopyRefused", "ClaudeAdCopyDraft", "generate_ad_copy", "rewrite_ad_copy"]
