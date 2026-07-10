"""
Module 6 extension (supplier order automation): once a customer confirms
a COD order over WhatsApp, automatically places a real supplier order for
every line item sourced from a supplier this app can place orders with
(CJdropshipping today -- see app.integrations.trend_providers.CJdropshippingClient).

Hooked in from app.webhooks.whatsapp._enqueue_reply_tasks, the exact same
commit-before-enqueue point Day 22's generate_waybill_for_order already
uses (see courier_tasks's module docstring for why that ordering matters).

A line item whose product isn't discovery:cjdropshipping-sourced is
silently skipped, not treated as an error -- every existing webhook/
AutoDS-sourced product (origin="shopify_webhook") is fulfilled through
AutoDS's own pre-existing supplier relationship, which this task does not
touch, replace, or duplicate. discovery:aliexpress/google_trends line
items are likewise skipped: no order-placement API was built for those
providers this phase (see STATUS.md).

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.integrations.trend_providers import CJdropshippingClient, SupplierOrderError
from app.models.guardrail_alert import AlertSeverity
from app.models.order_line_item import OrderLineItem
from app.repositories import order_line_item_repo, order_repo, product_repo
from app.services.alerting import record_guardrail_alert

logger = logging.getLogger("tasks.supplier_order")

_CJDROPSHIPPING_ORIGIN_PREFIX = "discovery:cjdropshipping"


async def _place_one_line_item(
    session: AsyncSession,
    *,
    order_id: int,
    order,
    line_item: OrderLineItem,
    cj_client: CJdropshippingClient | None,
) -> None:
    if line_item.supplier_order_id is not None:
        # Idempotency guard: this task could conceivably be enqueued twice
        # for the same order (e.g. a retried WhatsApp webhook delivery) --
        # never place a second real supplier order for one line item.
        return

    product = await product_repo.get_by_shopify_product_id(session, line_item.source_product_id)
    if product is None or not product.origin.startswith(_CJDROPSHIPPING_ORIGIN_PREFIX):
        return

    if cj_client is None:
        await order_line_item_repo.mark_supplier_order_failed(
            session, line_item, error="cjdropshipping credentials not configured"
        )
        await record_guardrail_alert(
            name="supplier_order_placement_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order_id} line_item_id={line_item.id}: cjdropshipping not configured",
            session=session,
            order_id=order_id,
            line_item_id=line_item.id,
        )
        return

    missing = [
        field_name
        for field_name, value in (
            ("customer_name", order.customer_name),
            ("shipping_city", order.shipping_city),
            ("shipping_country_code", order.shipping_country_code),
        )
        if not value
    ]
    if missing:
        error = f"missing required shipping fields: {', '.join(missing)}"
        await order_line_item_repo.mark_supplier_order_failed(session, line_item, error=error)
        await record_guardrail_alert(
            name="supplier_order_placement_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order_id} line_item_id={line_item.id}: {error}",
            session=session,
            order_id=order_id,
            line_item_id=line_item.id,
        )
        return

    # product.source_product_id for a discovery:cjdropshipping row is
    # always "cjdropshipping:<real CJ product id>" -- see
    # app.tasks.product_discovery_tasks._discover_trending_products_async.
    cj_product_id = product.source_product_id.split(":", 1)[1]

    try:
        result = await cj_client.place_order(
            source_product_id=cj_product_id,
            quantity=line_item.quantity,
            shipping_name=order.customer_name,
            shipping_address_line1=order.address_line,
            shipping_address_line2=None,
            shipping_city=order.shipping_city,
            shipping_country_code=order.shipping_country_code,
            shipping_postal_code=order.shipping_postal_code,
            shipping_phone=order.customer_phone,
        )
    except SupplierOrderError as exc:
        logger.warning(
            "place_supplier_orders_for_order: order_id=%s line_item_id=%s failed: %s", order_id, line_item.id, exc
        )
        await order_line_item_repo.mark_supplier_order_failed(session, line_item, error=str(exc))
        await record_guardrail_alert(
            name="supplier_order_placement_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order_id} line_item_id={line_item.id}: {exc}",
            session=session,
            order_id=order_id,
            line_item_id=line_item.id,
        )
        return

    await order_line_item_repo.apply_supplier_order(
        session, line_item, supplier_order_id=result.supplier_order_id, placed_at=datetime.now(timezone.utc)
    )
    logger.info(
        "place_supplier_orders_for_order: order_id=%s line_item_id=%s placed supplier_order_id=%s",
        order_id,
        line_item.id,
        result.supplier_order_id,
    )


async def _place_supplier_orders_for_order_async(order_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                if order is None:
                    logger.error("place_supplier_orders_for_order: order_id=%s not found", order_id)
                    return

                line_items = await order_line_item_repo.get_line_items_for_order(session, order_id)
                if not line_items:
                    return

                cj_client: CJdropshippingClient | None = None
                if settings.cjdropshipping_api_base_url and settings.cjdropshipping_api_key:
                    cj_client = CJdropshippingClient(
                        base_url=settings.cjdropshipping_api_base_url, api_key=settings.cjdropshipping_api_key
                    )

                for line_item in line_items:
                    await _place_one_line_item(
                        session, order_id=order_id, order=order, line_item=line_item, cj_client=cj_client
                    )
            finally:
                # AsyncSession does not commit on a clean exit -- see
                # app.tasks.product_pipeline's module docstring.
                await session.commit()
    finally:
        await engine.dispose()


@celery_app.task
def place_supplier_orders_for_order(order_id: int) -> None:
    asyncio.run(_place_supplier_orders_for_order_async(order_id))
