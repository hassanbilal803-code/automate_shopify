"""
Day 11: Real-Time Inventory & Price Sync Daemon.

`sync_all_products_inventory` runs on a Celery beat schedule (default
every INVENTORY_SYNC_POLL_INTERVAL_HOURS, 6h) and fans out one
`sync_single_product_inventory` task per ACTIVE product. Each per-product
task consumes from a shared Redis token bucket before calling the
supplier API -- a throttled attempt retries itself a few seconds later
rather than being dropped, so a fan-out of many products still all sync
within the same cycle, just paced out.

A supplier failure (including the supplier simply not being configured
yet -- AutoDS/backup account access is BLOCKED-ON-HUMAN per STATUS.md)
is recorded against the product and the cycle moves on, the same way
app.tasks.product_pipeline's publish step handles a ShopifyAdminError:
log it, don't retry-storm a condition a human has to actually fix.
`inventory_sync_consecutive_failures` accumulates across *cycles*
(every 6h), and crossing `inventory_sync_max_consecutive_failures`
fails the product over from the primary to the backup supplier.

Same fresh-engine-per-task pattern as every other Celery task in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.integrations.supplier_client import HttpSupplierClient, SupplierClient, SupplierClientError
from app.models.guardrail_alert import AlertSeverity
from app.models.product import SupplierSource
from app.repositories import product_repo
from app.services.alerting import record_guardrail_alert
from app.services.guardrails import is_supplier_cost_change_plausible
from app.services.inventory_sync import decide_inventory_sync, decide_should_failover_to_backup
from app.services.token_bucket_redis import try_consume

logger = logging.getLogger("tasks.inventory_sync")

_TOKEN_BUCKET_KEY = "inventory_sync:supplier_api_throttle"


class _ThrottledError(Exception):
    """
    `countdown` has a default for the same Celery-exception-pickling
    reason documented on app.tasks.product_pipeline._TransientPipelineError.
    """

    def __init__(self, message: str = "inventory sync throttled", *, countdown: int = 5):
        self.countdown = countdown
        super().__init__(message)


def _build_supplier_client(settings: Settings, *, source: SupplierSource) -> SupplierClient:
    if source == SupplierSource.PRIMARY:
        return HttpSupplierClient(
            base_url=settings.autods_api_base_url or "", api_key=settings.autods_api_key or "", name="autods"
        )
    return HttpSupplierClient(
        base_url=settings.backup_supplier_api_base_url or "",
        api_key=settings.backup_supplier_api_key or "",
        name="backup_supplier",
    )


async def _sync_single_product_async(product_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        allowed = await try_consume(
            redis_client,
            _TOKEN_BUCKET_KEY,
            capacity=settings.inventory_sync_token_bucket_capacity,
            refill_per_second=settings.inventory_sync_token_bucket_refill_per_second,
            now=time.time(),
        )
        if not allowed:
            raise _ThrottledError()

        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                product = await product_repo.get_by_id(session, product_id)
                if product is None:
                    logger.warning("sync_single_product_inventory: product_id=%s not found", product_id)
                    return

                try:
                    client = _build_supplier_client(settings, source=product.supplier_source)
                    snapshot = await client.fetch_snapshot(product.source_product_id)
                except SupplierClientError as exc:
                    await product_repo.record_inventory_sync_failure(session, product)
                    logger.error(
                        "product_id=%s inventory sync failed against %s supplier: %s",
                        product_id,
                        product.supplier_source.value,
                        exc,
                    )
                    if product.supplier_source == SupplierSource.PRIMARY and decide_should_failover_to_backup(
                        product.inventory_sync_consecutive_failures,
                        max_consecutive_failures=settings.inventory_sync_max_consecutive_failures,
                    ):
                        await product_repo.set_supplier_source(session, product, source=SupplierSource.BACKUP)
                        logger.warning(
                            "product_id=%s failed over from primary to backup supplier after %d consecutive failures",
                            product_id,
                            settings.inventory_sync_max_consecutive_failures,
                        )
                    return

                max_cost_change_multiple = Decimal(str(settings.supplier_cost_change_max_multiple))
                if not is_supplier_cost_change_plausible(
                    product.raw_cost, snapshot.cost, max_multiple=max_cost_change_multiple
                ):
                    # CLAUDE.md production bar: "every ... financial
                    # formula has an explicit, testable ceiling." Distrust
                    # the whole snapshot this cycle rather than cherry-
                    # picking which part of it to trust -- nothing on the
                    # product row is touched, so the next sync cycle
                    # naturally retries against (hopefully) a stable
                    # supplier response instead of a bad cost becoming the
                    # new baseline other comparisons build on.
                    await record_guardrail_alert(
                        name="supplier_cost_change_implausible",
                        severity=AlertSeverity.CRITICAL,
                        message=(
                            f"product_id={product_id} supplier-reported cost changed from "
                            f"{product.raw_cost} to {snapshot.cost} -- more than "
                            f"{max_cost_change_multiple}x in either direction, skipping this sync "
                            "cycle rather than pushing a potentially corrupted price to the live "
                            "storefront"
                        ),
                        session=session,
                        product_id=product_id,
                        previous_cost=str(product.raw_cost),
                        reported_cost=str(snapshot.cost),
                    )
                    return

                decision = decide_inventory_sync(
                    market=product.market,
                    snapshot=snapshot,
                    current_listed_price=product.listed_price,
                    current_is_in_stock=product.is_in_stock,
                    domestic_courier_fee=Decimal(str(settings.domestic_default_courier_fee_pkr)),
                    international_cost_multiplier=Decimal(str(settings.intl_cost_multiplier)),
                    international_flat_fee=Decimal(str(settings.intl_flat_fee_usd)),
                    domestic_cost_multiplier=Decimal(str(settings.domestic_cost_multiplier)),
                    domestic_rto_buffer=Decimal(str(settings.domestic_rto_buffer_pkr)),
                    domestic_rounding_increment=Decimal(str(settings.domestic_rounding_increment_pkr)),
                )

                if decision.stock_status_changed and not decision.is_in_stock:
                    # Day 26 [HARDENING] / Day 20's stockout circuit
                    # breaker: this is the same "went out of stock"
                    # condition Day 20 would use to pause the product's
                    # ad set once real ad accounts exist (#11,
                    # BLOCKED-ON-HUMAN) -- until then, at least make the
                    # transition into out-of-stock a durable, alertable
                    # event rather than a silent DB update.
                    await record_guardrail_alert(
                        name="stockout_circuit_breaker",
                        severity=AlertSeverity.WARNING,
                        message=f"product_id={product_id} went out of stock",
                        session=session,
                        product_id=product_id,
                        stock_quantity=snapshot.stock_quantity,
                    )

                if decision.price_changed or decision.stock_status_changed:
                    try:
                        publisher = ShopifyPublisher(settings, redis_client=redis_client)
                        if decision.price_changed:
                            await publisher.update_price(
                                shopify_product_id=product.shopify_product_id,
                                listed_price=decision.new_listed_price,
                                cost=decision.new_raw_cost,
                            )
                        if decision.stock_status_changed:
                            await publisher.set_availability(
                                shopify_product_id=product.shopify_product_id,
                                is_available=decision.is_in_stock,
                            )
                    except ShopifyAdminError as exc:
                        await product_repo.record_inventory_sync_failure(session, product)
                        logger.error("product_id=%s failed to push inventory sync to Shopify: %s", product_id, exc)
                        return

                await product_repo.apply_inventory_sync(
                    session,
                    product,
                    new_raw_cost=decision.new_raw_cost,
                    new_listed_price=decision.new_listed_price,
                    is_in_stock=decision.is_in_stock,
                    stock_quantity=snapshot.stock_quantity,
                    synced_at=datetime.now(timezone.utc),
                )
                logger.info(
                    "product_id=%s inventory synced: price_changed=%s stock_status_changed=%s is_in_stock=%s",
                    product_id,
                    decision.price_changed,
                    decision.stock_status_changed,
                    decision.is_in_stock,
                )
            finally:
                # AsyncSession does not commit on a clean exit -- see
                # app.tasks.product_pipeline's module docstring.
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


@celery_app.task(bind=True, max_retries=50, default_retry_delay=5)
def sync_single_product_inventory(self, product_id: int) -> None:
    try:
        asyncio.run(_sync_single_product_async(product_id))
    except _ThrottledError as exc:
        raise self.retry(exc=exc, countdown=exc.countdown)


async def _sync_all_products_async() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            products = await product_repo.list_active_products_for_sync(session)
    finally:
        await engine.dispose()

    for product in products:
        sync_single_product_inventory.delay(product.id)

    logger.info("sync_all_products_inventory: fanned out %d products", len(products))
    return len(products)


@celery_app.task
def sync_all_products_inventory() -> int:
    return asyncio.run(_sync_all_products_async())
