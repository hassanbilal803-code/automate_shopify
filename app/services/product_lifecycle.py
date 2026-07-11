"""
Module 1 extension (post-publish lifecycle review): the pasted
workflow's own "Bad products? -> Remove product" step. Complements
app.services.product_discovery (score_candidate/is_rejected, which only
ever run *before* a product exists) -- this is the honest follow-up for
a candidate that looked good at discovery time but simply didn't sell
once it was actually live, something no pre-publish signal can predict.
Pure logic, no I/O -- same convention as pricing.py/quality_filters.py/
product_discovery.py.
"""
from __future__ import annotations

from datetime import datetime


def is_underperforming(
    *,
    created_at: datetime,
    order_count: int,
    now: datetime,
    min_review_age_days: int,
    min_orders_required: int,
) -> bool:
    """
    A brand-new discovery-sourced product legitimately hasn't had
    traffic yet -- that's not failure, so nothing is judged before
    `min_review_age_days` has actually elapsed. After that, fewer than
    `min_orders_required` real orders means the AI's demand/trend signal
    didn't pan out in reality, not a guess -- the same "never fabricate,
    only act on what's actually observed" principle as score_candidate's
    own reasoning, just observed after publish instead of before it.
    """
    age_days = (now - created_at).days
    if age_days < min_review_age_days:
        return False
    return order_count < min_orders_required
