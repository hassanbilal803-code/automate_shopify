"""
Day 22: Courier API Integration. Enqueued right after a COD order is
confirmed via WhatsApp (app/webhooks/whatsapp.py) -- books a waybill
with the configured courier and stores the result on the order.

A courier failure (including the courier simply not being configured
yet -- Trax/PostEx contracts are BLOCKED-ON-HUMAN per STATUS.md #12) is
recorded as a CRITICAL guardrail alert (a paying customer confirmed
their order and we can't book a shipment for it -- a real operational
emergency, not a background sync miss like Day 11's stockout) and the
task returns rather than retry-storming a condition a human has to fix,
the same reasoning as app.tasks.product_pipeline's publish step and
app.tasks.inventory_sync_tasks's supplier-failure handling.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.courier_client import (
    CourierClient,
    CourierClientError,
    CourierWaybillRequest,
    HttpCourierClient,
)
from app.models.guardrail_alert import AlertSeverity
from app.models.order import OrderStatus
from app.repositories import order_repo
from app.services.alerting import record_guardrail_alert
from app.services.guardrails import is_courier_fee_plausible

logger = logging.getLogger("tasks.courier")


def _build_courier_client(settings: Settings) -> CourierClient:
    """Trax first if configured, else PostEx -- see Settings' courier fields for why this isn't a failover pair."""
    if settings.trax_api_base_url and settings.trax_api_key:
        return HttpCourierClient(base_url=settings.trax_api_base_url, api_key=settings.trax_api_key, name="trax")
    if settings.postex_api_base_url and settings.postex_api_key:
        return HttpCourierClient(
            base_url=settings.postex_api_base_url, api_key=settings.postex_api_key, name="postex"
        )
    raise CourierClientError("no courier configured: set TRAX_API_BASE_URL/TRAX_API_KEY or the PostEx equivalents")


async def _generate_waybill_async(order_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                order = await order_repo.get_by_id(session, order_id)
                if order is None:
                    logger.error("generate_waybill_for_order: order_id=%s not found", order_id)
                    return

                if order.status != OrderStatus.CONFIRMED:
                    logger.warning(
                        "order_id=%s not CONFIRMED (status=%s), skipping waybill generation",
                        order_id,
                        order.status.value,
                    )
                    return

                if order.waybill_number is not None:
                    # Idempotency on our side: a redelivered/retried task
                    # must not book a second waybill for the same order.
                    logger.info(
                        "order_id=%s already has waybill %s, skipping", order_id, order.waybill_number
                    )
                    return

                try:
                    client = _build_courier_client(settings)
                    result = await client.book_waybill(
                        CourierWaybillRequest(
                            order_reference=order.shopify_order_id,
                            customer_phone=order.customer_phone,
                            address_line=order.address_line,
                            cod_amount=order.subtotal,
                            currency=order.currency,
                        )
                    )
                except CourierClientError as exc:
                    await record_guardrail_alert(
                        name="courier_waybill_failed",
                        severity=AlertSeverity.CRITICAL,
                        message=f"order_id={order_id} failed to book a courier waybill: {exc}",
                        session=session,
                        order_id=order_id,
                        shopify_order_id=order.shopify_order_id,
                    )
                    logger.error("order_id=%s courier waybill booking failed: %s", order_id, exc)
                    return

                max_plausible_fee = Decimal(str(settings.courier_fee_max_plausible_pkr))
                effective_quoted_fee = result.quoted_fee
                if effective_quoted_fee is not None and not is_courier_fee_plausible(
                    effective_quoted_fee, max_plausible=max_plausible_fee
                ):
                    # CLAUDE.md production bar: "every ... financial
                    # formula has an explicit, testable ceiling." The
                    # waybill itself is real and still recorded below --
                    # only the fee figure is guarded, since a parsing bug
                    # or corrupted courier response should never silently
                    # corrupt the profitability model.
                    clipped_fee = max(Decimal("0"), min(effective_quoted_fee, max_plausible_fee))
                    await record_guardrail_alert(
                        name="courier_fee_implausible",
                        severity=AlertSeverity.CRITICAL,
                        message=(
                            f"order_id={order_id} courier-quoted fee {effective_quoted_fee} is outside "
                            f"the plausible range -- applying {clipped_fee} instead of the raw reported "
                            "figure; needs manual reconciliation"
                        ),
                        session=session,
                        order_id=order_id,
                        reported_quoted_fee=str(effective_quoted_fee),
                        applied_quoted_fee=str(clipped_fee),
                    )
                    effective_quoted_fee = clipped_fee

                await order_repo.apply_courier_waybill(
                    session,
                    order,
                    waybill_number=result.waybill_number,
                    courier_name=result.courier_name,
                    quoted_fee=effective_quoted_fee,
                    generated_at=datetime.now(timezone.utc),
                )
                logger.info(
                    "order_id=%s waybill booked: courier=%s waybill_number=%s",
                    order_id,
                    result.courier_name,
                    result.waybill_number,
                )
            finally:
                # AsyncSession does not commit on a clean exit -- see
                # app.tasks.product_pipeline's module docstring.
                await session.commit()
    finally:
        await engine.dispose()


@celery_app.task
def generate_waybill_for_order(order_id: int) -> None:
    asyncio.run(_generate_waybill_async(order_id))
