"""
Day 13/14: WhatsApp Confirm/Cancel state machine.

Pure logic, no I/O -- same rationale as fraud.py/pricing.py/quality_filters.py:
classification, session-window math, and the HITL routing decision are all
plain functions over plain inputs, so they're unit-testable without a
live WhatsApp Cloud API credential or a database. The storage-backed wiring
(looking up the order, persisting the transcript, actually sending a
message) lives in app.repositories.whatsapp_repo, app.integrations.
whatsapp_client, and app.tasks.whatsapp_tasks.

Two independent axes, easy to conflate, kept as separate functions:
  - What did the customer mean? (classify_button_reply / classify_free_text_reply)
  - Are we allowed to reply in free text, or does it have to be a template?
    (decide_outbound_reply_kind, driven by Meta's 24-hour session window)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

SESSION_WINDOW = timedelta(hours=24)

# Day 14 spec: "sub-85%-confidence replies route to a human support
# dashboard." Kept as a named constant (not inlined at every call site)
# since it's a business/ops decision, not an implementation detail --
# same treatment as the guardrail thresholds in services/guardrails.py.
DEFAULT_CONFIDENCE_THRESHOLD = 0.85

# Day 8's localization rule (Roman Urdu/English mix for the Pakistan
# domestic market) applies here too -- customers reply in whatever mix
# feels natural, not a single language.
CONFIRM_KEYWORDS: frozenset[str] = frozenset(
    {"confirm", "confirmed", "yes", "yeah", "yep", "ok", "okay", "haan", "han", "g", "ji", "theek hai", "theek"}
)
CANCEL_KEYWORDS: frozenset[str] = frozenset(
    {"cancel", "cancelled", "no", "nah", "nahi", "nai", "cancel kr dein", "cancel karo", "band karo"}
)

CONFIRM_BUTTON_ID = "confirm_order"
CANCEL_BUTTON_ID = "cancel_order"


class Intent(str, Enum):
    CONFIRM = "confirm"
    CANCEL = "cancel"
    UNKNOWN = "unknown"


class ReplyAction(str, Enum):
    CONFIRM_ORDER = "confirm_order"
    CANCEL_ORDER = "cancel_order"
    ROUTE_TO_HUMAN = "route_to_human"
    IGNORE = "ignore"


class OutboundKind(str, Enum):
    FREE_TEXT = "free_text"
    TEMPLATE_REQUIRED = "template_required"


@dataclass(frozen=True)
class ClassificationResult:
    intent: Intent
    confidence: float  # 0.0-1.0


def classify_button_reply(button_id: str) -> ClassificationResult:
    """
    Meta interactive button taps are unambiguous by construction -- the
    customer tapped a specific button, there's no NLU uncertainty, so
    confidence is always 1.0 for a recognized button id.
    """
    normalized = button_id.strip().lower()
    if normalized == CONFIRM_BUTTON_ID:
        return ClassificationResult(Intent.CONFIRM, 1.0)
    if normalized == CANCEL_BUTTON_ID:
        return ClassificationResult(Intent.CANCEL, 1.0)
    return ClassificationResult(Intent.UNKNOWN, 0.0)


def _contains_keyword(normalized: str, keywords: frozenset[str]) -> bool:
    """
    Word-boundary match, not substring containment -- `"no"` must not
    match inside `"not"`/`"know"`/`"now"`, and `"g"` must not match inside
    `"charging"`. `\\b` boundaries work the same for the single-word and
    multi-word keywords in CONFIRM_KEYWORDS/CANCEL_KEYWORDS since they
    anchor on the whole matched phrase, not per-word.
    """
    return any(re.search(rf"\b{re.escape(keyword)}\b", normalized) for keyword in keywords)


def classify_free_text_reply(text: str) -> ClassificationResult:
    """
    Keyword-overlap classifier for a customer who typed instead of
    tapping a button. This is deliberately not a real NLU model: Day 14's
    requirement is routing low-confidence replies to a human, not
    achieving high accuracy here, so a simple, auditable keyword match
    with a conservative confidence score is the right level of investment.
    """
    normalized = " ".join(text.strip().lower().split())
    if not normalized:
        return ClassificationResult(Intent.UNKNOWN, 0.0)

    confirm_hit = _contains_keyword(normalized, CONFIRM_KEYWORDS)
    cancel_hit = _contains_keyword(normalized, CANCEL_KEYWORDS)

    if confirm_hit and cancel_hit:
        # Contradictory signal (e.g. "confirm ya cancel karden?") --
        # never auto-act on ambiguity.
        return ClassificationResult(Intent.UNKNOWN, 0.3)
    if confirm_hit:
        # An exact single-keyword reply ("haan", "confirm") is much
        # higher-confidence than the same keyword buried in a longer,
        # noisier message.
        confidence = 0.95 if normalized in CONFIRM_KEYWORDS else 0.8
        return ClassificationResult(Intent.CONFIRM, confidence)
    if cancel_hit:
        confidence = 0.95 if normalized in CANCEL_KEYWORDS else 0.8
        return ClassificationResult(Intent.CANCEL, confidence)
    return ClassificationResult(Intent.UNKNOWN, 0.0)


def is_within_session_window(last_customer_message_at: datetime | None, *, now: datetime) -> bool:
    """Meta forbids free-form replies more than 24h after the customer's last inbound message."""
    if last_customer_message_at is None:
        return False
    return now - last_customer_message_at <= SESSION_WINDOW


def decide_outbound_reply_kind(last_customer_message_at: datetime | None, *, now: datetime) -> OutboundKind:
    if is_within_session_window(last_customer_message_at, now=now):
        return OutboundKind.FREE_TEXT
    return OutboundKind.TEMPLATE_REQUIRED


def decide_next_action(
    *,
    order_is_pending_confirmation: bool,
    classification: ClassificationResult,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> ReplyAction:
    """
    Day 14 [HIGH]: a reply below the confidence threshold always routes
    to a human, regardless of which intent it was classified as -- an
    incorrect auto-confirm or auto-cancel on a real COD order is worse
    than a slower human-reviewed response. An order that's no longer
    awaiting confirmation (already confirmed/cancelled/held) ignores
    further replies rather than re-processing a decision that's already
    been made.
    """
    if not order_is_pending_confirmation:
        return ReplyAction.IGNORE

    if classification.confidence < confidence_threshold:
        return ReplyAction.ROUTE_TO_HUMAN

    if classification.intent == Intent.CONFIRM:
        return ReplyAction.CONFIRM_ORDER
    if classification.intent == Intent.CANCEL:
        return ReplyAction.CANCEL_ORDER
    return ReplyAction.ROUTE_TO_HUMAN
