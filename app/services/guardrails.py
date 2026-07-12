"""
Financial and operational circuit breakers — Day 8 (AI provider spend
cap), Day 20 (inventory -> ad circuit breaker), Day 21 (ROAS floor /
daily ad spend cap), Day 24 (RTO penalty ceiling), and the Operational
Rules (chargeback ceiling, ad account diversification).

All pure functions: given the current numbers, return the decision. The
callers (a scheduled task polling ad metrics, a webhook reacting to a
stock-out) own fetching those numbers and acting on the decision — kept
separate so the actual guardrail thresholds are unit-testable without
mocking Meta/TikTok/AI-provider clients.
"""
from __future__ import annotations

from decimal import Decimal
from enum import Enum


# --- Day 21: ROAS floor ---

def should_pause_for_roas(trailing_48h_roas: Decimal, *, floor: Decimal = Decimal("2.0")) -> bool:
    """True if the campaign has been below the ROAS floor and must be auto-paused."""
    return trailing_48h_roas < floor


# --- Day 21 / Day 8: spend caps ---

def should_halt_for_spend_cap(spend_so_far: Decimal, *, daily_cap: Decimal) -> bool:
    """
    Shared by the ad daily-spend cap (Day 21) and the AI provider daily
    token/spend cap (Day 8 [CRITICAL]) — same shape of guardrail, same
    "hit the ceiling, stop immediately" semantics.
    """
    return spend_so_far >= daily_cap


# --- Day 20: inventory -> ad circuit breaker ---

def should_pause_ad_set_for_stockout(available_quantity: int) -> bool:
    """
    Day 20: an out-of-stock item must pause its ad set. `<= 0` rather
    than `== 0` so a corrective negative adjustment (e.g. an oversell
    correction) still triggers the pause instead of slipping through.
    """
    return available_quantity <= 0


# --- Operational Rules: chargeback ratio ceiling ---

class ChargebackAlertLevel(str, Enum):
    CLEAR = "clear"
    AMBER = "amber"
    HARD_STOP = "hard_stop"


def evaluate_chargeback_ratio(
    ratio: Decimal,
    *,
    amber_threshold: Decimal = Decimal("0.0075"),
    hard_stop_threshold: Decimal = Decimal("0.01"),
) -> ChargebackAlertLevel:
    """
    Operational Rules [CRITICAL]: 0.75% dispute rate is an amber alert,
    1% is a hard stop on new international ad spend — both processors
    suspend merchant accounts around the 1% mark.
    """
    if ratio >= hard_stop_threshold:
        return ChargebackAlertLevel.HARD_STOP
    if ratio >= amber_threshold:
        return ChargebackAlertLevel.AMBER
    return ChargebackAlertLevel.CLEAR


# --- Day 24: RTO penalty ceiling ---

def is_rto_penalty_plausible(rto_penalty: Decimal, *, max_plausible: Decimal = Decimal("1000")) -> bool:
    """
    CLAUDE.md production bar: "every ... financial formula (pricing, RTO
    penalties) has an explicit, testable ceiling." A courier's real
    per-order RTO fee legitimately varies by carrier/zone/weight (the
    roadmap's 150-250 PKR is a typical range, not a hard rule -- see
    app.services.rto_financial's own docstring on why `rto_penalty` is a
    parameter, not a constant), so this is deliberately not a strict
    150-250 range check. It exists to catch genuinely implausible values
    -- negative, or an order-of-magnitude outlier -- that indicate a
    parsing bug or corrupted courier response, before one silently
    corrupts the profitability model.
    """
    return Decimal("0") <= rto_penalty <= max_plausible


# --- Day 11: supplier cost-change ceiling ---

def is_supplier_cost_change_plausible(
    previous_cost: Decimal, new_cost: Decimal, *, max_multiple: Decimal = Decimal("5")
) -> bool:
    """
    CLAUDE.md production bar: "every ... financial formula (pricing, RTO
    penalties) has an explicit, testable ceiling." Day 11's sync daemon
    is the most consequential place this could go wrong: a supplier-
    reported cost drives a *fully automated* Shopify price push with no
    human in the loop at all (unlike Day 8's initial-publish review
    gate) -- a parsing bug or corrupted API response could otherwise
    silently overwrite the real, live storefront price.

    A relative-change ceiling, not an absolute one: a legitimate cost
    range varies enormously by product ($2 vs $200), so this catches an
    implausible *jump* (more than `max_multiple` in either direction)
    rather than gradual real market movement. `previous_cost <= 0` (no
    prior real cost to compare against, e.g. the very first sync) only
    applies the absolute floor below.
    """
    if new_cost < 0:
        return False
    if previous_cost <= 0:
        return True
    ratio = new_cost / previous_cost
    return (Decimal("1") / max_multiple) <= ratio <= max_multiple


# --- Day 22: courier-quoted fee ceiling ---

def is_courier_fee_plausible(quoted_fee: Decimal, *, max_plausible: Decimal = Decimal("1000")) -> bool:
    """
    CLAUDE.md production bar: "every ... financial formula ... has an
    explicit, testable ceiling." Same shape and reasoning as
    is_rto_penalty_plausible above, applied to the *other* courier-
    reported PKR figure that flows straight into the profitability
    model: `app.integrations.courier_client.CourierWaybillResult.quoted_fee`,
    written to `Order.courier_fee` by `order_repo.apply_courier_waybill`.
    Not a strict range check against `domestic_default_courier_fee_pkr`
    (200 PKR) -- a real quote legitimately varies by weight/zone -- just
    a ceiling against a parsing bug or corrupted response.
    """
    return Decimal("0") <= quoted_fee <= max_plausible


# --- Operational Rules: ad account diversification ---

def find_overconcentrated_ad_accounts(
    spend_by_account: dict[str, Decimal],
    *,
    max_share: Decimal = Decimal("0.40"),
) -> list[str]:
    """
    Operational Rules [HIGH]: never run more than ~40% of daily spend
    through a single ad account. Returns the account IDs currently over
    that share so the caller can shift budget toward the backup account(s).
    """
    total = sum(spend_by_account.values(), Decimal("0"))
    if total <= 0:
        return []

    return [
        account_id
        for account_id, spend in spend_by_account.items()
        if (spend / total) > max_share
    ]
