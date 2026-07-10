"""
P0.4 [CRITICAL] / Day 1: on-demand data subject request (DSR)
fulfillment -- the backend half of "a data-subject-request intake form
wired to P0.4." The public-facing intake form itself needs a real
storefront (Day 1, BLOCKED-ON-HUMAN #5, Shopify store); this module is
the part that doesn't.

Distinct from app.repositories.order_repo.scrub_expired_order_pii's
automatic age-based timer: a customer's explicit erasure request
shouldn't have to wait for the 180-day retention window on an
already-resolved order. It also can't erase Order data still needed to
fulfill an in-progress transaction -- an order still
PENDING_CONFIRMATION/CONFIRMED/HIGH_RISK_HOLD is refused with a clear
reason, not silently skipped, so whoever is handling the request knows
to follow up once it resolves rather than assuming it's done.

This is the pure decision logic only -- no I/O, same rationale as every
other services/ module here. app.services.dsr_orchestration is where
this gets wired to real repository calls.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.models.order import OrderStatus

# Same terminal-status set as the automatic retention timer
# (order_repo._TERMINAL_STATUSES_ELIGIBLE_FOR_PII_SCRUB) -- an explicit
# request just removes the *age* requirement, not the *status* one.
ERASABLE_ORDER_STATUSES = (OrderStatus.FULFILLED, OrderStatus.CANCELLED, OrderStatus.RTO)


@dataclass(frozen=True)
class OrderErasureOutcome:
    order_id: int
    shopify_order_id: str
    erased: bool
    reason: str | None = None


def decide_order_erasure(*, order_id: int, shopify_order_id: str, status: OrderStatus) -> OrderErasureOutcome:
    if status in ERASABLE_ORDER_STATUSES:
        return OrderErasureOutcome(order_id=order_id, shopify_order_id=shopify_order_id, erased=True)
    return OrderErasureOutcome(
        order_id=order_id,
        shopify_order_id=shopify_order_id,
        erased=False,
        reason=f"order still {status.value} -- data may be needed to complete an in-progress transaction",
    )
