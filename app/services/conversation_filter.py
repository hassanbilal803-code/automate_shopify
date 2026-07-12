"""
Module 7 extension (AI conversation responder): Keyword Blacklist
Interceptor for AI-generated WhatsApp replies.

Distinct from Day 18's ad-copy filter (app/services/ad_copy_filter.py)
-- that one guards ad-account-suspension risk on Meta/TikTok; this one
guards the far more direct risk of an AI reply unilaterally committing
the business to something over a live customer conversation (a refund,
a discount, a guarantee, a legal claim) that app.ai.conversation_client's
system prompt already tells the AI provider never to promise, but a keyword
safety net catches it if the model slips anyway -- same "prompt
instructions are not enforcement, a check is" philosophy as every other
compliance gate in this codebase. Shares the same word-boundary-safe
matcher (app/services/keyword_matching.py) as every other filter here.

Pure logic, no I/O -- same rationale as every other services/ module here.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.services.keyword_matching import find_matching_keyword

# Not exhaustive -- a starting set of phrases that would commit the
# business to something an automated reply must never promise
# unilaterally: refunds/compensation, discounts, guarantees, medical/
# legal claims. Extend via the WHATSAPP_AI_RESTRICTED_KEYWORDS env var
# in production, same convention as DEFAULT_RESTRICTED_AD_KEYWORDS.
DEFAULT_RESTRICTED_CONVERSATION_KEYWORDS: frozenset[str] = frozenset(
    {
        "refund",
        "full refund",
        "money back",
        "compensation",
        "free replacement",
        "discount",
        "coupon code",
        "promo code",
        "guarantee",
        "guaranteed",
        "100% guaranteed",
        "lawsuit",
        "sue us",
        "legal action",
        "cure",
        "prescription",
        "diagnose",
    }
)


@dataclass(frozen=True)
class ConversationComplianceResult:
    matched_keyword: str | None = None

    @property
    def passed(self) -> bool:
        return self.matched_keyword is None


def check_conversation_reply_compliance(
    *,
    reply: str,
    restricted_keywords: frozenset[str] = DEFAULT_RESTRICTED_CONVERSATION_KEYWORDS,
) -> ConversationComplianceResult:
    """Checked before an AI-generated reply is ever sent to a real customer -- see app.tasks.conversation_tasks."""
    matched = find_matching_keyword(reply, restricted_keywords)
    return ConversationComplianceResult(matched_keyword=matched)
