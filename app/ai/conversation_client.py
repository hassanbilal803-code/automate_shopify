"""
Module 7 extension (AI conversation responder): AI-generated replies to
inbound WhatsApp messages that the deterministic state machine
(app.services.whatsapp_state_machine) couldn't classify as a clear
confirm/cancel -- e.g. "when will this arrive?", "is this waterproof?".

Same shape as app/ai/enrichment_client.py and app/ai/ad_copy_client.py:
structured output via the configured AIProvider (app/integrations/ai/),
spend checked before and recorded after every call against the same
shared daily cap in app/ai/spend_tracker.py (this draws from the same
total AI spend limit as enrichment/ad-copy, not a separate per-feature
cap).

Deliberately narrow: the AI is given only the product's own FAQs/bullet
points (Module 4's `Product.faqs`/`bullet_points`) and the order's
current status -- never invited to invent shipping dates, discounts,
refund/guarantee promises, or policies not explicitly provided. If it
can't answer confidently from that material, `can_answer_confidently`
must be false; app.tasks.conversation_tasks then falls back to the
pre-existing Day 14 human-review queue exactly as if this feature never
ran, rather than sending a guessed answer. A keyword safety net
(app.services.conversation_filter) double-checks the reply before it's
ever sent, since a system prompt is an instruction, not an enforcement
mechanism.
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, Field
from redis.asyncio import Redis

from app.ai.spend_tracker import assert_within_spend_cap, estimate_cost_usd, record_spend
from app.core.config import Settings
from app.integrations.ai.base import AIProviderError, get_ai_provider

logger = logging.getLogger("ai.conversation")

SYSTEM_PROMPT = """You are a customer support assistant replying to a customer's WhatsApp \
message about their order from a Shopify store.

Answer ONLY using the product information and order status provided below. \
Never invent shipping dates, discounts, refunds, compensation, guarantees, \
medical/legal claims, or any policy not explicitly given to you here -- if \
the customer asks about something not covered by the information provided, \
or if you are not confident you can answer accurately and honestly, set \
can_answer_confidently to false rather than guessing. Keep replies short \
(1-3 sentences), friendly, and suitable for a WhatsApp message."""


class ConversationError(Exception):
    """Base for all conversation-reply generation failures the caller should catch and route to a failure state."""


class ConversationRefused(ConversationError):
    """The AI provider's safety classifiers declined the request."""

    def __init__(self, category: str | None):
        self.category = category
        super().__init__(f"AI provider refused the conversation reply request (category={category})")


class ConversationDraft(BaseModel):
    model_config = {"extra": "forbid"}

    reply: str = Field(min_length=1, max_length=1000)
    # If false, `reply` is not sent -- app.tasks.conversation_tasks
    # falls back to the existing human-review queue instead. Kept as a
    # required field (not inferred from reply content) so the AI must
    # make an explicit, auditable confidence call rather than us
    # guessing at it from text alone.
    can_answer_confidently: bool


def _build_user_prompt(
    *, order_status: str, product_titles: list[str], bullet_points: list[str], faqs: list[dict], customer_message: str
) -> str:
    faq_lines = "\n".join(f"Q: {faq['question']}\nA: {faq['answer']}" for faq in faqs) or "(none available)"
    return (
        f"Order status: {order_status}\n"
        f"Product(s) in this order: {', '.join(product_titles) or '(unknown)'}\n"
        f"Product facts: {'; '.join(bullet_points) or '(none available)'}\n"
        f"Product FAQs:\n{faq_lines}\n\n"
        f"Customer's message: {customer_message}\n\n"
        "Write the reply."
    )


async def generate_conversation_reply(
    *,
    order_status: str,
    product_titles: list[str],
    bullet_points: list[str],
    faqs: list[dict],
    customer_message: str,
    redis_client: Redis,
    settings: Settings,
) -> ConversationDraft:
    if not settings.gemini_api_key:
        raise ConversationError("GEMINI_API_KEY is not configured")

    await assert_within_spend_cap(redis_client, settings)

    user_prompt = _build_user_prompt(
        order_status=order_status,
        product_titles=product_titles,
        bullet_points=bullet_points,
        faqs=faqs,
        customer_message=customer_message,
    )

    provider = get_ai_provider(settings)
    try:
        result = await provider.generate_structured(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            response_schema=ConversationDraft,
            max_tokens=500,
        )
    except AIProviderError as exc:
        raise ConversationError(str(exc)) from exc

    cost = estimate_cost_usd(input_tokens=result.input_tokens, output_tokens=result.output_tokens, settings=settings)
    await record_spend(redis_client, cost)

    if result.refused:
        logger.warning("AI provider refused conversation reply request category=%s", result.refusal_reason)
        raise ConversationRefused(result.refusal_reason)

    assert isinstance(result.parsed, ConversationDraft)
    return result.parsed


__all__ = [
    "ConversationError",
    "ConversationRefused",
    "ConversationDraft",
    "generate_conversation_reply",
]
