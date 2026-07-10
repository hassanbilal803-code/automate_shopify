"""Day 12/13/15: order persistence backing the fraud engine and WhatsApp confirmation flow."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order, OrderStatus
from app.schemas.enrichment import MarketLocale
from app.services.fraud import RiskTag, normalize_pakistani_phone

# P0.4 [CRITICAL]: only orders in one of these terminal states are
# eligible for PII scrubbing -- an order still PENDING_CONFIRMATION,
# CONFIRMED, or HIGH_RISK_HOLD may still need its real phone/address for
# fulfillment or support, regardless of age.
_TERMINAL_STATUSES_ELIGIBLE_FOR_PII_SCRUB = (OrderStatus.FULFILLED, OrderStatus.CANCELLED, OrderStatus.RTO)
_REDACTED_PLACEHOLDER = "[REDACTED]"


async def get_by_id(session: AsyncSession, order_id: int) -> Order | None:
    return await session.get(Order, order_id)


async def get_by_shopify_order_id(session: AsyncSession, shopify_order_id: str) -> Order | None:
    result = await session.execute(select(Order).where(Order.shopify_order_id == shopify_order_id))
    return result.scalar_one_or_none()


async def create_order(
    session: AsyncSession,
    *,
    shopify_order_id: str,
    market: MarketLocale,
    customer_phone: str,
    address_line: str,
    subtotal: Decimal,
    currency: str,
    risk_tag: RiskTag,
    duplicate_of_order_id: int | None = None,
    whatsapp_opt_in: bool = False,
    customer_name: str | None = None,
    shipping_city: str | None = None,
    shipping_country_code: str | None = None,
    shipping_postal_code: str | None = None,
) -> Order:
    """
    Idempotent on `shopify_order_id` for the same reason as
    `upsert_ingested_product` -- a redelivered orders/create webhook must
    not create a second row. `DO NOTHING` (not `DO UPDATE`) because an
    order's identifying fields shouldn't silently change on redelivery;
    the first successfully-processed delivery wins.
    """
    status = OrderStatus.HIGH_RISK_HOLD if risk_tag == RiskTag.HIGH_RISK_HOLD else OrderStatus.PENDING_CONFIRMATION

    stmt = (
        pg_insert(Order)
        .values(
            shopify_order_id=shopify_order_id,
            market=market,
            status=status,
            risk_tag=risk_tag,
            customer_phone=customer_phone,
            address_line=address_line,
            subtotal=subtotal,
            currency=currency,
            duplicate_of_order_id=duplicate_of_order_id,
            whatsapp_opt_in=whatsapp_opt_in,
            customer_name=customer_name,
            shipping_city=shipping_city,
            shipping_country_code=shipping_country_code,
            shipping_postal_code=shipping_postal_code,
        )
        .on_conflict_do_nothing(index_elements=[Order.shopify_order_id])
        .returning(Order)
    )
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    await session.flush()
    row = result.scalar_one_or_none()
    if row is not None:
        return row

    # Conflict hit DO NOTHING -- fetch and return the existing row so the
    # caller (webhook handler) still gets a well-formed Order back instead
    # of None, matching "redelivery is a no-op success" semantics.
    existing = await session.execute(select(Order).where(Order.shopify_order_id == shopify_order_id))
    return existing.scalar_one()


async def get_pending_confirmation_by_phone(session: AsyncSession, phone: str) -> Order | None:
    """
    Matches by normalized phone: the stored `customer_phone` preserves
    whatever format Shopify checkout captured, while inbound WhatsApp
    messages arrive in Meta's own digit-only sender format -- an exact
    string match would miss most real messages. Scoped to orders still
    PENDING_CONFIRMATION and newest-first, so an older, already-resolved
    order for the same customer never shadows their current one. Bounded
    to the most recent 500 pending orders rather than a full table scan;
    at COD order volumes this is a generous margin, and if it's ever not,
    a normalized_phone column with an index is the follow-up (matching
    the pattern already used in app/models/blacklist.py).

    Ordered by `id DESC`, not `created_at DESC`: Postgres's `now()`
    (what `server_default=func.now()` uses) is transaction time, not
    per-statement time, so two orders created in the same transaction
    get an identical `created_at` -- the auto-increment id is the only
    column that reliably reflects insertion order in that case.
    """
    target = normalize_pakistani_phone(phone)
    result = await session.execute(
        select(Order).where(Order.status == OrderStatus.PENDING_CONFIRMATION).order_by(Order.id.desc()).limit(500)
    )
    for order in result.scalars():
        if normalize_pakistani_phone(order.customer_phone) == target:
            return order
    return None


async def apply_fulfillment_summary(
    session: AsyncSession,
    order: Order,
    *,
    fulfillment_group_count: int,
    estimated_net_profit: Decimal | None,
) -> None:
    """Day 15: derived from grouping this order's line items by vendor -- see app/services/split_shipment.py."""
    order.fulfillment_group_count = fulfillment_group_count
    order.estimated_net_profit = estimated_net_profit
    await session.flush()


async def mark_rto(session: AsyncSession, order: Order, *, rto_penalty: Decimal) -> None:
    """
    Day 24: courier reports the package returned to origin. Recomputes
    `estimated_net_profit` by subtracting the penalty from whatever the
    Day 15 split-shipment calculation already produced -- if that was
    `None` (indeterminate cost data), it stays `None` rather than
    inventing a number from a partial calculation.
    """
    order.status = OrderStatus.RTO
    order.rto_penalty = rto_penalty
    if order.estimated_net_profit is not None:
        order.estimated_net_profit = order.estimated_net_profit - rto_penalty
    await session.flush()


async def mark_confirmed(session: AsyncSession, order: Order) -> None:
    order.status = OrderStatus.CONFIRMED
    await session.flush()


async def mark_cancelled(session: AsyncSession, order: Order) -> None:
    order.status = OrderStatus.CANCELLED
    await session.flush()


async def update_last_customer_message_at(session: AsyncSession, order: Order, *, at: datetime) -> None:
    order.last_customer_message_at = at
    await session.flush()


async def scrub_expired_order_pii(session: AsyncSession, *, retention_days: int) -> int:
    """
    P0.4 [CRITICAL]: a real retention/deletion procedure for checkout
    PII, not just a published policy page -- mirrors
    whatsapp_repo.purge_expired_messages' reasoning but scrubs rather
    than deletes: financial/accounting fields (subtotal, status, market,
    courier_fee, rto_penalty, estimated_net_profit) must be retained for
    bookkeeping even once the customer's contact/address PII no longer
    needs to be. Only orders in a terminal status are eligible -- see
    `_TERMINAL_STATUSES_ELIGIBLE_FOR_PII_SCRUB`.

    Naturally idempotent to re-run: the `customer_phone !=` guard means
    an already-scrubbed row is never re-selected, so running this daily
    (or however Celery beat is scheduled) never re-touches old rows or
    inflates the returned count on subsequent runs.

    Returns the number of rows scrubbed so the scheduled task can log an
    auditable trail of what was purged and when.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    stmt = (
        update(Order)
        .where(
            Order.status.in_(_TERMINAL_STATUSES_ELIGIBLE_FOR_PII_SCRUB),
            Order.updated_at < cutoff,
            Order.customer_phone != _REDACTED_PLACEHOLDER,
        )
        .values(
            customer_phone=_REDACTED_PLACEHOLDER,
            address_line=_REDACTED_PLACEHOLDER,
            customer_name=None,
            shipping_city=None,
            shipping_country_code=None,
            shipping_postal_code=None,
        )
    )
    # synchronize_session=False: this bulk UPDATE's WHERE clause can't be
    # safely re-evaluated in Python against whatever Order objects happen
    # to already be loaded in the session (e.g. `updated_at` may not
    # reflect the server-computed onupdate value yet) -- SQLAlchemy's
    # default "evaluate" strategy did exactly that and incorrectly wrote
    # the SET values onto an in-memory object whose row the DB-level
    # WHERE clause correctly did NOT match. Bypassing session sync
    # entirely is safe here: nothing in this task's own session needs
    # those in-memory objects kept live afterward.
    result = await session.execute(stmt, execution_options={"synchronize_session": False})
    await session.flush()
    return result.rowcount or 0


async def find_by_normalized_phone(session: AsyncSession, *, normalized_phone: str) -> list[Order]:
    """
    P0.4 [CRITICAL] / Day 1: backs on-demand data subject requests (see
    app.services.dsr_orchestration) -- unlike
    get_pending_confirmation_by_phone, this deliberately scans *every*
    order regardless of status or age, not just the most recent 500
    pending ones. A DSR needs every order for this person, including
    old, already-resolved ones the bounded/status-scoped lookup would
    correctly (for its own purpose) ignore. Acceptable here because a
    DSR is a rare, manually-triggered, non-latency-sensitive operation,
    not a hot path.
    """
    result = await session.execute(select(Order))
    return [o for o in result.scalars() if normalize_pakistani_phone(o.customer_phone) == normalized_phone]


async def erase_order_pii_now(session: AsyncSession, order: Order) -> None:
    """
    P0.4 [CRITICAL] / Day 1: unconditional single-order PII scrub for an
    explicit data subject request -- unlike scrub_expired_order_pii,
    this has no age check (a customer's request shouldn't wait for the
    retention window), only the caller's own status check
    (app.services.data_subject_requests.decide_order_erasure). A plain
    ORM attribute assignment on an already-loaded single object, not a
    bulk Core UPDATE -- none of the synchronize_session pitfall
    documented on scrub_expired_order_pii applies here.
    """
    order.customer_phone = _REDACTED_PLACEHOLDER
    order.address_line = _REDACTED_PLACEHOLDER
    order.customer_name = None
    order.shipping_city = None
    order.shipping_country_code = None
    order.shipping_postal_code = None
    await session.flush()


async def apply_courier_waybill(
    session: AsyncSession,
    order: Order,
    *,
    waybill_number: str,
    courier_name: str,
    quoted_fee: Decimal | None,
    generated_at: datetime,
) -> None:
    """
    Day 22: persists a successfully-booked courier waybill.
    `quoted_fee` of `None` (the courier's booking response didn't return
    one) leaves `courier_fee` untouched rather than writing `None` over
    a previously-known value -- matching product_repo.apply_inventory_sync's
    convention for the same "some responses just don't have this field" shape.
    """
    order.waybill_number = waybill_number
    order.courier_name = courier_name
    order.courier_waybill_generated_at = generated_at
    if quoted_fee is not None:
        order.courier_fee = quoted_fee
    await session.flush()
