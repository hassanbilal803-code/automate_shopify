"""
Day 24: RTO Financial Daemon & Automated Profit Calculation.

Parses a courier's "returned to origin" event back into the order's
profitability model (Day 15's split-shipment number, minus the RTO
penalty) and feeds the customer's phone into the RTO blacklist -- closing
the loop with the Day 12 fraud engine, which checks new orders against
exactly that table.

Not yet wired to a real trigger: Day 22's courier integration now books
a real waybill (see app/tasks/courier_tasks.py), but a courier's later
"returned to origin" status update -- whatever shape that actually
takes (webhook callback vs. polling, payload format) -- is genuinely
unknown without real Trax/PostEx API docs, which don't exist yet
(courier contracts are BLOCKED-ON-HUMAN, #12 in STATUS.md). Deliberately
not building a speculative webhook/poller for an integration shape we'd
be guessing at -- same reasoning as not inventing Day 19/20's ad-campaign
data model speculatively. Built and tested now as a plain orchestration
function over two already-existing, already-tested repositories, so
it's ready to wire the moment the real trigger's shape is known --
deliberately *not* exposed as an HTTP endpoint in the meantime either
way, since this app has no admin-auth story yet and an unauthenticated
"mark any order RTO" route would be a real security hole, not a
shortcut worth taking.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guardrail_alert import AlertSeverity
from app.models.order import Order
from app.repositories import blacklist_repo, order_repo
from app.services.alerting import record_guardrail_alert
from app.services.guardrails import is_rto_penalty_plausible


async def apply_rto_to_order(
    session: AsyncSession,
    order: Order,
    *,
    rto_penalty: Decimal,
    reason: str = "RTO",
    max_plausible_penalty: Decimal = Decimal("1000"),
) -> None:
    """
    `rto_penalty` is a parameter, not a constant here -- the roadmap notes
    couriers charge 150-250 PKR depending on carrier/zone, and the real
    figure comes from the courier's own response, not a value this
    codebase should guess at.

    CLAUDE.md production bar: "every ... financial formula ... has an
    explicit, testable ceiling." The return-to-origin event itself (order
    status, repeat-offender blacklist) is recorded unconditionally -- that
    part is true regardless of what penalty the courier billed. Only the
    *financial figure* is guarded: an implausible value (negative, or an
    order-of-magnitude outlier -- see
    app.services.guardrails.is_rto_penalty_plausible) is never applied
    as-is, since a parsing bug or corrupted courier response would
    otherwise silently corrupt `estimated_net_profit`. Clipped to 0 (below
    the floor) or the ceiling (above it) instead, with a CRITICAL alert
    either way so a human knows the real figure needs reconciling.
    """
    effective_penalty = rto_penalty
    if not is_rto_penalty_plausible(rto_penalty, max_plausible=max_plausible_penalty):
        effective_penalty = max(Decimal("0"), min(rto_penalty, max_plausible_penalty))
        await record_guardrail_alert(
            name="rto_penalty_implausible",
            severity=AlertSeverity.CRITICAL,
            message=(
                f"order_id={order.id} courier-reported RTO penalty {rto_penalty} is outside the "
                f"plausible range (0-{max_plausible_penalty}) -- applying {effective_penalty} instead "
                "of the raw reported figure; needs manual reconciliation"
            ),
            session=session,
            order_id=order.id,
            reported_rto_penalty=str(rto_penalty),
            applied_rto_penalty=str(effective_penalty),
        )

    await order_repo.mark_rto(session, order, rto_penalty=effective_penalty)
    await blacklist_repo.add_or_increment(
        session,
        phone=order.customer_phone,
        reason=f"{reason}: order {order.shopify_order_id}",
    )
