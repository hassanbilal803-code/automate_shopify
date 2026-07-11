"""Day 15: order line item persistence -- resolves each item's cost from our own Product table by source_product_id."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order_line_item import OrderLineItem
from app.models.product import Product
from app.webhooks.shopify_mapping import ParsedLineItem


async def count_orders_for_product(session: AsyncSession, shopify_product_id: str) -> int:
    """
    Module 1 extension (post-publish lifecycle review): how many real
    orders this product has ever appeared in. Counts every distinct
    order_id regardless of the order's current status/risk_tag -- a
    placed order is a real demand signal for the product even if it
    later gets RTO'd, refunded, or held for fraud review; this is a
    demand check (did anyone want this?), not a revenue check.
    """
    stmt = select(func.count(func.distinct(OrderLineItem.order_id))).where(
        OrderLineItem.source_product_id == shopify_product_id
    )
    result = await session.execute(stmt)
    return result.scalar_one()


async def _get_costs_by_source_product_id(
    session: AsyncSession, source_product_ids: list[str]
) -> dict[str, Decimal]:
    if not source_product_ids:
        return {}
    result = await session.execute(
        select(Product.source_product_id, Product.raw_cost).where(
            Product.source_product_id.in_(source_product_ids)
        )
    )
    return {row.source_product_id: row.raw_cost for row in result}


async def create_line_items(
    session: AsyncSession, order_id: int, parsed_items: list[ParsedLineItem]
) -> list[OrderLineItem]:
    """
    Persists one row per Shopify order line item, resolving each item's
    `unit_cost` from our own Product table by `source_product_id`. A line
    item whose product we haven't ingested yet (e.g. it was never pushed
    through the Day 7 product-created webhook) gets `unit_cost=None` --
    the split-shipment profitability calculation treats that as
    "insufficient data", never as a silent zero.
    """
    costs = await _get_costs_by_source_product_id(
        session, [item.source_product_id for item in parsed_items]
    )

    rows = [
        OrderLineItem(
            order_id=order_id,
            source_product_id=item.source_product_id,
            vendor=item.vendor,
            quantity=item.quantity,
            unit_price=item.unit_price,
            unit_cost=costs.get(item.source_product_id),
        )
        for item in parsed_items
    ]
    session.add_all(rows)
    await session.flush()
    return rows


async def get_line_items_for_order(session: AsyncSession, order_id: int) -> list[OrderLineItem]:
    result = await session.execute(select(OrderLineItem).where(OrderLineItem.order_id == order_id))
    return list(result.scalars().all())


async def apply_supplier_order(
    session: AsyncSession,
    line_item: OrderLineItem,
    *,
    supplier_order_id: str,
    placed_at: datetime,
) -> None:
    """Module 6 extension: persists a successfully-placed supplier order for this line item."""
    line_item.supplier_order_id = supplier_order_id
    line_item.supplier_order_placed_at = placed_at
    line_item.supplier_order_error = None
    await session.flush()


async def mark_supplier_order_failed(session: AsyncSession, line_item: OrderLineItem, *, error: str) -> None:
    """
    Module 6 extension: records why placement failed so a human can
    investigate (see scripts/business_dashboard.py's follow-up
    `supplier-orders` subcommand) without digging through logs -- same
    "flag, don't fake" convention as Product.enrichment_error. Does not
    touch `supplier_order_id`/`supplier_order_placed_at`: a failed attempt
    never fabricates a placed order.
    """
    line_item.supplier_order_error = error
    await session.flush()


async def apply_tracking(
    session: AsyncSession,
    line_item: OrderLineItem,
    *,
    tracking_number: str,
    tracking_carrier: str | None,
) -> None:
    """Module 6 extension: persists tracking once app.tasks.supplier_order_tasks.sync_supplier_tracking_numbers finds the supplier order has shipped."""
    line_item.tracking_number = tracking_number
    line_item.tracking_carrier = tracking_carrier
    await session.flush()


async def list_line_items_awaiting_tracking(session: AsyncSession) -> list[OrderLineItem]:
    """
    Module 6 extension: every line item with a placed-but-not-yet-shipped
    supplier order -- the working set for
    sync_supplier_tracking_numbers's polling sweep. Scoped to
    `supplier_order_id IS NOT NULL AND tracking_number IS NULL`: a line
    item that was never placed (no supplier account configured, or a
    non-CJdropshipping product) or that already has tracking is correctly
    excluded rather than re-polled forever.
    """
    result = await session.execute(
        select(OrderLineItem).where(
            OrderLineItem.supplier_order_id.is_not(None),
            OrderLineItem.tracking_number.is_(None),
        )
    )
    return list(result.scalars().all())
