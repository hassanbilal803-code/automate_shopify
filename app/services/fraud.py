"""
Day 12: Localized Address Scrubbing & Fraud Engine.

Two independent checks, both pure functions here so they're testable
without Redis/Postgres. The storage-backed wiring (pulling "recent
orders in the last 10 minutes" from Redis, persisting the blacklist
table) belongs in a repository layer that calls these — kept out of this
module on purpose so the fraud logic itself has no I/O to mock in tests.

Levenshtein distance is hand-rolled rather than pulled in as a C
extension dependency: order addresses are short strings, so the O(n*m)
DP table is fast enough, and it removes a native-build dependency from
the deploy image.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum


def levenshtein_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)

    previous_row = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current_row = [i]
        for j, char_b in enumerate(b, start=1):
            insert_cost = current_row[j - 1] + 1
            delete_cost = previous_row[j] + 1
            substitute_cost = previous_row[j - 1] + (char_a != char_b)
            current_row.append(min(insert_cost, delete_cost, substitute_cost))
        previous_row = current_row

    return previous_row[-1]


def similarity_ratio(a: str, b: str) -> float:
    """1.0 = identical, 0.0 = completely different. Case/whitespace-normalized."""
    norm_a = " ".join(a.strip().lower().split())
    norm_b = " ".join(b.strip().lower().split())
    if not norm_a and not norm_b:
        return 1.0

    distance = levenshtein_distance(norm_a, norm_b)
    longest = max(len(norm_a), len(norm_b))
    return 1.0 - (distance / longest) if longest else 1.0


def normalize_pakistani_phone(raw: str) -> str:
    """
    Collapses the common input variants (0300..., +92300..., 92300...,
    with/without spaces or dashes) to a single canonical +923XXXXXXXXX
    form, so blacklist matching isn't defeated by formatting differences.
    """
    digits = re.sub(r"[^\d]", "", raw)
    if digits.startswith("0092"):
        digits = digits[2:]
    if digits.startswith("92"):
        return f"+{digits}"
    if digits.startswith("0"):
        return f"+92{digits[1:]}"
    return f"+92{digits}"


class RiskTag(str, Enum):
    CLEAR = "clear"
    HIGH_RISK_HOLD = "high_risk_hold"


@dataclass(frozen=True)
class OrderFingerprint:
    order_id: str
    customer_phone: str
    address_line: str
    created_at: datetime


DEFAULT_DEDUP_WINDOW = timedelta(minutes=10)
DEFAULT_SIMILARITY_THRESHOLD = 0.85


def find_duplicate_order(
    candidate: OrderFingerprint,
    recent_orders: list[OrderFingerprint],
    *,
    window: timedelta = DEFAULT_DEDUP_WINDOW,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> OrderFingerprint | None:
    """
    Returns the matching prior order if `candidate` looks like a
    multi-click duplicate of something placed within the rolling window,
    else None. Matches on same phone number OR near-identical address —
    either alone is enough, since a customer double-clicking checkout
    may re-type the address slightly differently but keeps the same phone.
    """
    candidate_phone = normalize_pakistani_phone(candidate.customer_phone)

    for order in recent_orders:
        if order.order_id == candidate.order_id:
            continue
        if candidate.created_at - order.created_at > window:
            continue
        if order.created_at - candidate.created_at > window:
            continue

        same_phone = normalize_pakistani_phone(order.customer_phone) == candidate_phone
        similar_address = similarity_ratio(order.address_line, candidate.address_line) >= similarity_threshold

        if same_phone or similar_address:
            return order

    return None


def check_rto_blacklist(phone: str, blacklisted_phones: set[str]) -> RiskTag:
    normalized = normalize_pakistani_phone(phone)
    normalized_blacklist = {normalize_pakistani_phone(p) for p in blacklisted_phones}
    return RiskTag.HIGH_RISK_HOLD if normalized in normalized_blacklist else RiskTag.CLEAR
