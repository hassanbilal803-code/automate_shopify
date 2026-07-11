"""
Module 6 extension (supplier order automation): once a customer confirms
a COD order over WhatsApp, automatically places a real supplier order for
every line item sourced from a supplier this app can genuinely place
orders with -- CJdropshipping, AliExpress, and 1688 today (all three
carry a real place_order/get_order_status pair -- see each client's own
docstring in app.integrations.trend_providers for why exactly these
three and not the others). Since discovery-time "cheapest supplier wins"
dedup (app.services.product_discovery.select_cheapest_across_providers)
already picked the best source *before* a Product row ever exists, this
task doesn't need its own price-comparison step -- it just routes to
whichever of the three order-capable clients the product's own origin
says.

Hooked in from app.webhooks.whatsapp._enqueue_reply_tasks, the exact same
commit-before-enqueue point Day 22's generate_waybill_for_order already
uses (see courier_tasks's module docstring for why that ordering matters).

A line item whose product isn't discovery-sourced at all
(origin="shopify_webhook") is silently skipped -- it's fulfilled through
AutoDS's own pre-existing supplier relationship, which this task does not
touch, replace, or duplicate. A line item sourced from a discovery
provider this app *can't* place orders with (Temu, Etsy, Amazon PA-API,
Alibaba.com, TikTok Shop, Google Trends, or the web-search provider) is
NOT silently skipped -- that's a genuine capability gap, not routine, so
it's flagged with its own guardrail alert (WARNING, not the CRITICAL used
for a real configured-but-failing placement) so a human knows to fulfill
that order manually.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal

import redis.asyncio as redis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.integrations.trend_providers import A1688Client, AliExpressClient, CJdropshippingClient, SupplierOrderError
from app.integrations.whatsapp_client import WhatsAppClient, WhatsAppClientError
from app.models.guardrail_alert import AlertSeverity
from app.models.order import Order
from app.models.order_line_item import OrderLineItem
from app.models.whatsapp_message import MessageDirection
from app.repositories import order_line_item_repo, order_repo, product_repo, whatsapp_repo
from app.services.alerting import record_guardrail_alert
from app.services.whatsapp_state_machine import OutboundKind, decide_outbound_reply_kind

logger = logging.getLogger("tasks.supplier_order")

SupplierOrderClient = CJdropshippingClient | AliExpressClient | A1688Client

# Every provider name in app.integrations.trend_providers with a real
# place_order/get_order_status pair. Anything discovered but not in this
# set (temu/etsy/amazon_paapi/alibaba/tiktok_shop/google_trends/
# web_trend_search) genuinely has no per-customer order-placement API --
# see each client's own docstring for why -- and is routed to the
# "unsupported" alert path below, not treated as "not configured yet".
_ORDER_CAPABLE_PROVIDERS = frozenset({"cjdropshipping", "aliexpress", "1688"})


def _build_order_clients(settings: Settings) -> dict[str, SupplierOrderClient]:
    clients: dict[str, SupplierOrderClient] = {}
    if settings.cjdropshipping_api_base_url and settings.cjdropshipping_api_key:
        clients["cjdropshipping"] = CJdropshippingClient(
            base_url=settings.cjdropshipping_api_base_url, api_key=settings.cjdropshipping_api_key
        )
    if settings.aliexpress_api_base_url and settings.aliexpress_api_key:
        clients["aliexpress"] = AliExpressClient(
            base_url=settings.aliexpress_api_base_url, api_key=settings.aliexpress_api_key
        )
    if settings.a1688_api_base_url and settings.a1688_app_key and settings.a1688_app_secret:
        clients["1688"] = A1688Client(
            base_url=settings.a1688_api_base_url,
            app_key=settings.a1688_app_key,
            app_secret=settings.a1688_app_secret,
            cny_to_usd_rate=Decimal(str(settings.cny_to_usd_rate)),
        )
    return clients


def _origin_provider_name(origin: str) -> str | None:
    """`"discovery:aliexpress"` -> `"aliexpress"`; anything not discovery-sourced (e.g. `"shopify_webhook"`) -> None."""
    if not origin.startswith("discovery:"):
        return None
    return origin.split(":", 1)[1]


async def _place_one_line_item(
    session: AsyncSession,
    *,
    order_id: int,
    order,
    line_item: OrderLineItem,
    clients: dict[str, SupplierOrderClient],
) -> None:
    if line_item.supplier_order_id is not None:
        # Idempotency guard: this task could conceivably be enqueued twice
        # for the same order (e.g. a retried WhatsApp webhook delivery) --
        # never place a second real supplier order for one line item.
        return

    product = await product_repo.get_by_shopify_product_id(session, line_item.source_product_id)
    if product is None:
        return

    provider_name = _origin_provider_name(product.origin)
    if provider_name is None:
        return

    if provider_name not in _ORDER_CAPABLE_PROVIDERS:
        error = f"no order-placement API exists for supplier '{provider_name}'"
        await order_line_item_repo.mark_supplier_order_failed(session, line_item, error=error)
        await record_guardrail_alert(
            name="supplier_order_placement_unsupported",
            severity=AlertSeverity.WARNING,
            message=f"order_id={order_id} line_item_id={line_item.id}: {error} -- needs manual fulfillment",
            session=session,
            order_id=order_id,
            line_item_id=line_item.id,
        )
        return

    client = clients.get(provider_name)
    if client is None:
        await order_line_item_repo.mark_supplier_order_failed(
            session, line_item, error=f"{provider_name} credentials not configured"
        )
        await record_guardrail_alert(
            name="supplier_order_placement_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order_id} line_item_id={line_item.id}: {provider_name} not configured",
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

    # product.source_product_id for a discovery-sourced row is always
    # "<provider>:<real supplier product id>" -- see
    # app.tasks.product_discovery_tasks._discover_trending_products_async.
    supplier_product_id = product.source_product_id.split(":", 1)[1]

    try:
        result = await client.place_order(
            source_product_id=supplier_product_id,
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
            "place_supplier_orders_for_order: order_id=%s line_item_id=%s provider=%s failed: %s",
            order_id,
            line_item.id,
            provider_name,
            exc,
        )
        await order_line_item_repo.mark_supplier_order_failed(session, line_item, error=str(exc))
        await record_guardrail_alert(
            name="supplier_order_placement_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order_id} line_item_id={line_item.id} provider={provider_name}: {exc}",
            session=session,
            order_id=order_id,
            line_item_id=line_item.id,
        )
        return

    await order_line_item_repo.apply_supplier_order(
        session, line_item, supplier_order_id=result.supplier_order_id, placed_at=datetime.now(timezone.utc)
    )
    logger.info(
        "place_supplier_orders_for_order: order_id=%s line_item_id=%s provider=%s placed supplier_order_id=%s",
        order_id,
        line_item.id,
        provider_name,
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

                clients = _build_order_clients(settings)

                for line_item in line_items:
                    await _place_one_line_item(
                        session, order_id=order_id, order=order, line_item=line_item, clients=clients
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


async def _notify_customer_of_tracking(
    session: AsyncSession, order: Order, *, settings: Settings, tracking_number: str, tracking_carrier: str | None
) -> None:
    """
    Same Meta 24h free-form session-window constraint as
    app.tasks.whatsapp_tasks._send_order_state_ack_async: by the time a
    supplier order actually ships, the customer's last inbound message
    (their WhatsApp confirm reply) is very likely well outside that
    window. There is no Meta-approved "shipping update" template (only
    the initial order_confirmation_cod template is approved), so the
    honest behavior here -- matching that task's own precedent exactly
    -- is to alert a human rather than attempt a doomed free-text send.
    """
    outbound_kind = decide_outbound_reply_kind(order.last_customer_message_at, now=datetime.now(timezone.utc))
    if outbound_kind == OutboundKind.TEMPLATE_REQUIRED:
        await record_guardrail_alert(
            name="whatsapp_tracking_notify_outside_session_window",
            severity=AlertSeverity.WARNING,
            message=(
                f"order_id={order.id} tracking notification could not be sent as free text -- "
                "outside Meta's 24h session window and no approved shipping-update template exists"
            ),
            session=session,
            order_id=order.id,
        )
        logger.warning(
            "order_id=%s tracking notify skipped -- outside 24h session window, no fallback template", order.id
        )
        return

    carrier_suffix = f" via {tracking_carrier}" if tracking_carrier else ""
    body = f"Good news! Your order {order.shopify_order_id} has shipped{carrier_suffix}. Tracking number: {tracking_number}"

    try:
        client = WhatsAppClient(settings)
        await client.send_text(phone=order.customer_phone, body=body)
    except WhatsAppClientError as exc:
        logger.warning("order_id=%s tracking notify failed: %s", order.id, exc)
        return

    await whatsapp_repo.log_message(
        session, order_id=order.id, phone=order.customer_phone, direction=MessageDirection.OUTBOUND, body=body
    )
    logger.info("order_id=%s tracking notification sent", order.id)


async def _sync_one_line_item(
    session: AsyncSession,
    line_item: OrderLineItem,
    *,
    settings: Settings,
    clients: dict[str, SupplierOrderClient],
    redis_client: Redis,
) -> None:
    product = await product_repo.get_by_shopify_product_id(session, line_item.source_product_id)
    provider_name = _origin_provider_name(product.origin) if product is not None else None
    client = clients.get(provider_name) if provider_name is not None else None
    if client is None:
        # Not (or no longer) pollable this sweep -- product missing,
        # provider unsupported, or its credentials aren't configured.
        # Nothing new to record; picked up again once that changes, same
        # "not configured yet" honesty as everywhere else in this codebase.
        return

    try:
        status_result = await client.get_order_status(line_item.supplier_order_id)
    except SupplierOrderError as exc:
        logger.warning(
            "sync_supplier_tracking_numbers: line_item_id=%s status check failed: %s", line_item.id, exc
        )
        return

    if status_result.tracking_number is None:
        # Not shipped yet -- normal, not an error; picked up again next sweep.
        return

    await order_line_item_repo.apply_tracking(
        session,
        line_item,
        tracking_number=status_result.tracking_number,
        tracking_carrier=status_result.tracking_carrier,
    )

    order = await order_repo.get_by_id(session, line_item.order_id)
    if order is None:
        logger.error(
            "sync_supplier_tracking_numbers: line_item_id=%s references missing order_id=%s",
            line_item.id,
            line_item.order_id,
        )
        return

    try:
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        await publisher.add_fulfillment_tracking(
            shopify_order_id=order.shopify_order_id,
            tracking_number=status_result.tracking_number,
            tracking_carrier=status_result.tracking_carrier,
        )
    except ShopifyAdminError as exc:
        # Tracking is still recorded on our own side above -- a Shopify
        # push failure here means the storefront's fulfillment status is
        # stale, a real but lesser problem than losing the tracking
        # number outright, so this is CRITICAL (customer-facing data is
        # now out of sync) but not a reason to skip notifying the
        # customer, who has a real tracking number regardless of whether
        # Shopify's own UI reflects it yet.
        await record_guardrail_alert(
            name="supplier_tracking_shopify_push_failed",
            severity=AlertSeverity.CRITICAL,
            message=f"order_id={order.id} line_item_id={line_item.id}: {exc}",
            session=session,
            order_id=order.id,
            line_item_id=line_item.id,
        )
        logger.error("order_id=%s tracking push to Shopify failed: %s", order.id, exc)

    await _notify_customer_of_tracking(
        session,
        order,
        settings=settings,
        tracking_number=status_result.tracking_number,
        tracking_carrier=status_result.tracking_carrier,
    )


async def _sync_supplier_tracking_numbers_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    synced = 0
    try:
        clients = _build_order_clients(settings)
        if not clients:
            # Nothing to poll -- same "not configured yet" honesty as
            # every other unconfigured provider in this codebase.
            return 0

        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                line_items = await order_line_item_repo.list_line_items_awaiting_tracking(session)
                for line_item in line_items:
                    before = line_item.tracking_number
                    await _sync_one_line_item(
                        session, line_item, settings=settings, clients=clients, redis_client=redis_client
                    )
                    if line_item.tracking_number is not None and before is None:
                        synced += 1
            finally:
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()

    return synced


@celery_app.task
def sync_supplier_tracking_numbers() -> int:
    """Module 6 extension: scheduled via Celery beat -- see app/core/celery_app.py's beat_schedule."""
    synced = asyncio.run(_sync_supplier_tracking_numbers_async())
    logger.info("sync_supplier_tracking_numbers: synced %d line items", synced)
    return synced
