"""
AI-Powered Shopify Category Metafields (Priority 2 -- AI Inference).

User's explicit spec: real supplier-provided attribute data always wins
(Priority 1 -- see app/tasks/attribute_inference_tasks.py for where that
priority order is actually enforced; no real supplier integration
populates it yet, see app/integrations/trend_providers.py's own module
docstring). When supplier data is missing, the AI infers a fixed set of
Shopify-standard product attributes from what this app already knows
(title/description/bullets/category/SEO copy) -- never from data it
doesn't have (no vision/image input yet, see this module's own docstring
below) -- with a confidence score per attribute. A confidence below
Settings.metafield_ai_confidence_threshold (default 0.90) means the
value is recorded for visibility but never written to Shopify -- see
attribute_inference_tasks.py.

Same shape as app/ai/enrichment_client.py -- narrow structured-output
contract, get_ai_provider(settings).generate_structured(...), spend-cap
check/record before/after against the same shared daily cap.

The attribute set below is deliberately fixed and small, not a free-form
dynamic schema -- it's exactly the set of real Shopify category
metafields confirmed live this session across this app's 8 mapped
top-level taxonomy categories (Color, Pattern: most categories;
Target gender: Apparel & Accessories; Safety certifications: Electronics;
Care instructions: Health & Beauty), plus `material`, which Shopify
exposes as a standard metafield template even though it wasn't observed
on any of our 8 top-level categories directly. Vision (passing the
product's generated image to the AI for genuinely image-derived
attributes like color) is a real, buildable next step -- `AIProvider.
generate_structured` is text-only today, and extending it is its own
scoped change, not silently included here.
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
from app.integrations.ai.base import AIProviderError, get_ai_provider
from app.models.product import Product

logger = logging.getLogger("ai.attribute_inference")

SYSTEM_PROMPT = """You are a product data analyst filling in structured e-commerce \
attributes (Color, Pattern, Material, Target gender, Age group, Safety \
certifications, Care instructions) for a Shopify catalog.

For every attribute, only respond with a value if you can infer it with \
genuinely high confidence from the title, description, bullet points, and \
category you're given. If an attribute isn't mentioned or clearly implied \
by the text, leave it out entirely -- do not guess a plausible-sounding \
value just to fill the field.

`color` and `pattern` must describe the literal, physical color/pattern of \
the product itself (its housing, body, fabric, casing, or packaging) -- \
never an effect, glow, ambiance, mood, or scene the product produces or \
depicts. For example, a "sunset projection lamp" that casts an orange \
glow is not itself orange unless the text says the lamp's own housing is \
orange -- if only the *effect* has a color, leave `color` out entirely \
rather than describing the effect. When a list of real allowed values is \
given to you for `color` and/or `pattern`, choose only from that exact \
list (case-insensitive match is fine) or leave the attribute out -- never \
invent a descriptive name (like "Sunset (Warm Orange/Red)") that isn't on \
the list, since it can't actually be stored as a real category value.

Never invent certifications, safety ratings, compliance claims, or any \
regulated/measurable fact (organic certification, safety certification, \
electrical ratings, ingredients) unless the source text explicitly states \
it. A vague or generic product description does not justify a specific \
certification claim.

For every attribute you do return, include a confidence score from 0.0 to \
1.0 reflecting how certain you genuinely are, not how confident you sound. \
Reserve 0.90+ for cases where the text leaves little real doubt (e.g. the \
title literally says "Black Leather Handbag" -> color=Black at very high \
confidence). Use a lower score for a reasonable but not certain inference \
(e.g. inferring "Cotton" for a "soft casual t-shirt" with no fabric \
mentioned) rather than omitting it outright -- the caller decides what to \
do with a lower-confidence guess, your job is just to score it honestly."""


class InferredAttribute(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field(min_length=1, max_length=200)
    confidence: float = Field(ge=0.0, le=1.0)


class AttributeInferenceDraft(BaseModel):
    """
    Narrow structured-output contract -- only these seven keys, matching
    exactly what app/integrations/shopify_admin.py's
    attach_category_metafields can actually do something real with (a
    confirmed category-metafield write path for color/pattern, a
    custom.<key> fallback for the rest -- see that module's own
    docstring for the honest distinction).
    """

    model_config = {"extra": "forbid"}

    color: InferredAttribute | None = None
    pattern: InferredAttribute | None = None
    material: InferredAttribute | None = None
    target_gender: InferredAttribute | None = None
    age_group: InferredAttribute | None = None
    safety_certifications: InferredAttribute | None = None
    care_instructions: InferredAttribute | None = None


class AttributeInferenceError(Exception):
    """Base for all attribute-inference failures the pipeline should catch and route to a failure state."""


class AttributeInferenceRefused(AttributeInferenceError):
    """The AI provider's safety classifiers declined the request."""

    def __init__(self, category: str | None):
        self.category = category
        super().__init__(f"AI provider refused the attribute inference request (category={category})")


def _build_user_prompt(
    product: Product, *, valid_colors: list[str] | None = None, valid_patterns: list[str] | None = None
) -> str:
    bullet_points_text = (
        "\n".join(f"- {point}" for point in product.bullet_points) if product.bullet_points else "(none yet)"
    )
    prompt = (
        f"Category: {product.category.value}\n"
        f"Title: {product.title or product.raw_title}\n"
        f"Description / raw supplier description: {product.raw_description or '(none provided)'}\n"
        f"Bullet points:\n{bullet_points_text}\n"
        f"SEO meta description: {product.meta_description or '(none yet)'}\n\n"
    )
    if valid_colors:
        prompt += (
            f"Real allowed values for `color` (choose one of these, or leave `color` out "
            f"entirely if none genuinely matches the product's own physical color): "
            f"{', '.join(valid_colors)}\n"
        )
    if valid_patterns:
        prompt += (
            f"Real allowed values for `pattern` (choose one of these, or leave `pattern` out "
            f"entirely if none genuinely matches): {', '.join(valid_patterns)}\n"
        )
    prompt += (
        "\nInfer whichever of color, pattern, material, target_gender, age_group, "
        "safety_certifications, and care_instructions you can determine with genuine "
        "confidence from the text above. Omit any attribute you can't support."
    )
    return prompt


async def infer_product_attributes(
    product: Product,
    *,
    redis_client: Redis,
    settings: Settings,
    valid_colors: list[str] | None = None,
    valid_patterns: list[str] | None = None,
) -> AttributeInferenceDraft:
    if not settings.gemini_api_key:
        raise AttributeInferenceError("GEMINI_API_KEY is not configured")

    await assert_within_spend_cap(redis_client, settings)

    provider = get_ai_provider(settings)
    try:
        result = await provider.generate_structured(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=_build_user_prompt(product, valid_colors=valid_colors, valid_patterns=valid_patterns),
            response_schema=AttributeInferenceDraft,
            max_tokens=1000,
        )
    except AIProviderError as exc:
        raise AttributeInferenceError(str(exc)) from exc

    cost = estimate_cost_usd(input_tokens=result.input_tokens, output_tokens=result.output_tokens, settings=settings)
    await record_spend(redis_client, cost)

    if result.refused:
        logger.warning(
            "AI provider refused attribute inference for product_id=%s category=%s",
            product.id,
            result.refusal_reason,
        )
        raise AttributeInferenceRefused(result.refusal_reason)

    draft = result.parsed
    assert isinstance(draft, AttributeInferenceDraft)
    return draft


__all__ = [
    "AttributeInferenceDraft",
    "AttributeInferenceError",
    "AttributeInferenceRefused",
    "InferredAttribute",
    "infer_product_attributes",
]
