"""Day 15: order line item persistence -- resolves each item's cost from our own Product table by source_product_id."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order_line_item import OrderLineItem
from app.models.product import Product
from app.webhooks.shopify_mapping import ParsedLineItem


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
