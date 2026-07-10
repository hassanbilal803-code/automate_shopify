"""
Day 7: /webhook/product-created, /webhook/order-created

Order of operations matters here and is deliberate for both routes:
  1. Read the raw body (before any parsing).
  2. Verify HMAC against the raw bytes.
  3. Only after verification, claim idempotency and parse JSON.
Verifying before deduping means an attacker can't use a duplicate,
unsigned request to probe whether a real webhook_id already exists.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal

import redis.exceptions
from fastapi import APIRouter, Header, HTTPException, Request, status

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.idempotency import claim_webhook_delivery, release_webhook_delivery
from app.core.redis_client import get_redis
from app.core.security import verify_shopify_hmac
from app.repositories import blacklist_repo, order_line_item_repo, order_repo, product_repo
from app.schemas.enrichment import MarketLocale
from app.services.fraud import OrderFingerprint, RiskTag
from app.services.fraud_window import check_and_record_order, remove_recorded_order
from app.services.split_shipment import LineItem, calculate_order_profitability
from app.webhooks.shopify_mapping import (
    WebhookPayloadError,
    parse_order_created_payload,
    parse_product_created_payload,
)

logger = logging.getLogger("webhooks.shopify")

router = APIRouter(prefix="/webhook", tags=["webhooks"])


async def _claim_or_503(redis_client, webhook_id: str, *, namespace: str) -> bool:
    """
    Day 25 failover drill: claim_webhook_delivery's own Redis call was
    the first thing in each route to touch an external dependency, and
    an unreachable Redis raised straight through FastAPI's default
    handler as a bare "Internal Server Error" 500 -- not a crash exactly
    (Shopify still retries on any non-2xx), but not the clean, logged
    503 every other known-unavailable-dependency case in this app
    returns. Centralizing the catch here gives both routes the same
    behavior as a genuinely down Redis: a clear 503, not a raw traceback.
    """
    try:
        return await claim_webhook_delivery(redis_client, webhook_id, namespace=namespace)
    except redis.exceptions.RedisError as exc:
        logger.error("Redis unreachable while claiming webhook_id=%s: %s", webhook_id, exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="temporarily unavailable") from None


@router.post("/product-created", status_code=status.HTTP_200_OK)
async def product_created(
    request: Request,
    x_shopify_hmac_sha256: str = Header(default=""),
    x_shopify_webhook_id: str = Header(default=""),
):
    settings = get_settings()
    raw_body = await request.body()

    if not settings.shopify_webhook_secret:
        # Fail loudly in any environment where this route is reachable
        # but the vault hasn't injected the secret yet — silently
        # accepting unverifiable webhooks is worse than downtime.
        logger.error("SHOPIFY_WEBHOOK_SECRET is not configured; rejecting webhook")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="webhook secret not configured")

    if not verify_shopify_hmac(raw_body, x_shopify_hmac_sha256, settings.shopify_webhook_secret):
        logger.warning("Rejected webhook with invalid HMAC signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature")

    if not x_shopify_webhook_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="missing X-Shopify-Webhook-Id")

    redis_client = get_redis()
    is_new = await _claim_or_503(redis_client, x_shopify_webhook_id, namespace="shopify:product-created")
    if not is_new:
        logger.info("Dropped duplicate webhook delivery %s", x_shopify_webhook_id)
        return {"status": "duplicate_ignored"}

    payload = json.loads(raw_body)

    try:
        parsed = parse_product_created_payload(payload)
    except WebhookPayloadError as exc:
        logger.warning("Rejected malformed product-created payload: %s", exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        async with get_sessionmaker()() as session:
            product = await product_repo.upsert_ingested_product(
                session,
                source_product_id=parsed.source_product_id,
                market=parsed.market,
                category=parsed.category,
                raw_cost=parsed.raw_cost,
                currency=parsed.currency,
                raw_image_urls=parsed.raw_image_urls,
                raw_title=parsed.raw_title,
                raw_description=parsed.raw_description,
            )
            await session.commit()
            product_id = product.id

        # Enqueue as a background task rather than doing enrichment/pricing/
        # publish inline in the request — Shopify expects a fast 2xx and will
        # treat a slow handler as a failure worth retrying. Imported here
        # (not at module scope) so importing this router doesn't require a
        # configured Celery broker at import time (e.g. in tests).
        from app.tasks.product_pipeline import process_product_created

        process_product_created.delay(product_id)
    except Exception:
        # Day 25 failover drill: anything failing here (Postgres/Redis
        # unreachable) happened after the idempotency claim above but
        # before this delivery's outcome was durably committed and
        # enqueued -- release the claim so Shopify's retry of this exact
        # delivery is processed for real instead of silently dropped as
        # a duplicate of a delivery that never actually ran. Every
        # operation in this block is safe to redo from scratch: the
        # upsert is ON CONFLICT DO UPDATE, and a fresh enqueue is exactly
        # what a retry should do.
        await release_webhook_delivery(redis_client, x_shopify_webhook_id, namespace="shopify:product-created")
        logger.error("product-created webhook processing failed, webhook_id=%s", x_shopify_webhook_id, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="temporarily unavailable") from None

    logger.info("Accepted product-created webhook for product_id=%s (row id=%s)", parsed.source_product_id, product_id)

    return {"status": "accepted"}


@router.post("/order-created", status_code=status.HTTP_200_OK)
async def order_created(
    request: Request,
    x_shopify_hmac_sha256: str = Header(default=""),
    x_shopify_webhook_id: str = Header(default=""),
):
    """
    Day 12: Localized Address Scrubbing & Fraud Engine, wired to a real
    order-created webhook. Runs Levenshtein dedup + RTO-blacklist checks
    before persisting the order, and tags it High-Risk-Hold rather than
    rejecting the webhook outright -- Shopify still needs its 2xx, and a
    held order is a human-review decision, not a webhook-layer one.
    """
    settings = get_settings()
    raw_body = await request.body()

    if not settings.shopify_webhook_secret:
        logger.error("SHOPIFY_WEBHOOK_SECRET is not configured; rejecting webhook")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="webhook secret not configured")

    if not verify_shopify_hmac(raw_body, x_shopify_hmac_sha256, settings.shopify_webhook_secret):
        logger.warning("Rejected order webhook with invalid HMAC signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid signature")

    if not x_shopify_webhook_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="missing X-Shopify-Webhook-Id")

    redis_client = get_redis()
    is_new = await _claim_or_503(redis_client, x_shopify_webhook_id, namespace="shopify:order-created")
    if not is_new:
        logger.info("Dropped duplicate order webhook delivery %s", x_shopify_webhook_id)
        return {"status": "duplicate_ignored"}

    payload = json.loads(raw_body)

    try:
        parsed = parse_order_created_payload(payload)
    except WebhookPayloadError as exc:
        logger.warning("Rejected malformed order-created payload: %s", exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    fingerprint = OrderFingerprint(
        order_id=parsed.shopify_order_id,
        customer_phone=parsed.customer_phone,
        address_line=parsed.address_line,
        created_at=datetime.now(timezone.utc),
    )

    try:
        async with get_sessionmaker()() as session:
            blacklisted_phones = await blacklist_repo.get_all_normalized_phones(session)
            risk_tag, duplicate = await check_and_record_order(
                redis_client,
                fingerprint,
                market=parsed.market.value,
                blacklisted_phones=blacklisted_phones,
            )

            duplicate_of_order_id = None
            if duplicate is not None:
                duplicate_row = await order_repo.get_by_shopify_order_id(session, duplicate.order_id)
                duplicate_of_order_id = duplicate_row.id if duplicate_row is not None else None

            order = await order_repo.create_order(
                session,
                shopify_order_id=parsed.shopify_order_id,
                market=parsed.market,
                customer_phone=parsed.customer_phone,
                address_line=parsed.address_line,
                subtotal=parsed.subtotal,
                currency=parsed.currency,
                risk_tag=risk_tag,
                duplicate_of_order_id=duplicate_of_order_id,
                whatsapp_opt_in=parsed.whatsapp_opt_in,
                customer_name=parsed.customer_name,
                shipping_city=parsed.shipping_city,
                shipping_country_code=parsed.shipping_country_code,
                shipping_postal_code=parsed.shipping_postal_code,
            )

            # Day 15: split-shipment router. Computed regardless of risk_tag --
            # a held order still benefits from knowing its real profitability
            # once a human reviews it. courier_fee_per_shipment is the same
            # domestic-COD placeholder Day 9 pricing already uses; Day 3's
            # international formula bakes shipping into its flat fee rather
            # than modeling a distinct per-shipment courier cost, so
            # international orders use 0 here rather than an invented number.
            line_items = await order_line_item_repo.create_line_items(session, order.id, parsed.line_items)
            if line_items:
                courier_fee_per_shipment = (
                    Decimal(str(settings.domestic_default_courier_fee_pkr))
                    if parsed.market == MarketLocale.PAKISTAN_DOMESTIC
                    else Decimal("0")
                )
                profitability = calculate_order_profitability(
                    [
                        LineItem(
                            source_product_id=item.source_product_id,
                            vendor=item.vendor,
                            quantity=item.quantity,
                            unit_price=item.unit_price,
                            unit_cost=item.unit_cost,
                        )
                        for item in line_items
                    ],
                    courier_fee_per_shipment=courier_fee_per_shipment,
                )
                await order_repo.apply_fulfillment_summary(
                    session,
                    order,
                    fulfillment_group_count=profitability.fulfillment_group_count,
                    estimated_net_profit=profitability.net_profit,
                )
                if profitability.fulfillment_group_count > 1:
                    logger.info(
                        "order %s splits across %d vendors (%s); estimated net profit %s",
                        parsed.shopify_order_id,
                        profitability.fulfillment_group_count,
                        ", ".join(sorted({item.vendor for item in line_items})),
                        profitability.net_profit,
                    )

            await session.commit()

        # Day 13 [CRITICAL]: only ever enqueued for an order that (a) opted in
        # at checkout and (b) is actually awaiting confirmation -- a
        # high-risk-hold order never gets an automated Confirm/Cancel prompt.
        # Imported here, not at module scope, for the same reason as the
        # product pipeline's task import above: no Celery broker required at
        # import time.
        if parsed.whatsapp_opt_in and risk_tag == RiskTag.CLEAR:
            from app.tasks.whatsapp_tasks import send_order_confirmation_template

            send_order_confirmation_template.delay(order.id)
    except Exception:
        # Day 25 failover drill: anything failing here (Postgres/Redis
        # unreachable) happened after both the idempotency claim above
        # and check_and_record_order's unconditional fraud-window write,
        # but before this delivery's outcome was durably committed --
        # release both so Shopify's retry of this exact delivery is
        # processed for real, and doesn't misfire as a self-duplicate
        # against its own never-actually-persisted attempt.
        await release_webhook_delivery(redis_client, x_shopify_webhook_id, namespace="shopify:order-created")
        await remove_recorded_order(redis_client, fingerprint, market=parsed.market.value)
        logger.error("order-created webhook processing failed, webhook_id=%s", x_shopify_webhook_id, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="temporarily unavailable") from None

    if duplicate is not None:
        logger.warning(
            "order %s flagged as likely duplicate of %s", parsed.shopify_order_id, duplicate.order_id
        )

    logger.info(
        "Accepted order-created webhook for order_id=%s risk_tag=%s (row id=%s)",
        parsed.shopify_order_id,
        risk_tag.value,
        order.id,
    )

    return {"status": "accepted", "risk_tag": risk_tag.value}
