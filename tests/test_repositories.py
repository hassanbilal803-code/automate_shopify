"""
Repository-layer integration tests against a real Postgres. Unlike the rest
of the suite (which fakes Redis/DB at the boundary so it runs anywhere),
these exercise `sqlalchemy.dialects.postgresql.insert(...).on_conflict_do_*`
-- a Postgres-dialect construct that can't be faked with a plain mock and
doesn't run against SQLite. CI provisions a Postgres service and runs
`alembic upgrade head` before pytest (see .github/workflows/ci.yml); locally,
`docker compose up -d && alembic upgrade head` (per README.md) does the same.

Each test runs inside a transaction that's rolled back afterward, so tests
don't need to truncate tables or leak state into each other.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.models.ad_copy import AdCopyComplianceStatus
from app.models.order import OrderStatus
from app.models.product import ProductStatus, SupplierSource
from app.models.whatsapp_message import MessageDirection
from app.models.guardrail_alert import AlertSeverity
from app.models.product_attribute import AttributeSource, AttributeWritePath
from app.repositories import (
    ad_copy_repo,
    blacklist_repo,
    dashboard_repo,
    guardrail_alert_repo,
    order_line_item_repo,
    order_repo,
    product_attribute_repo,
    product_repo,
    whatsapp_repo,
)
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services import rto_financial
from app.services.fraud import RiskTag
from app.webhooks.shopify_mapping import ParsedLineItem

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def db_session():
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        await engine.dispose()
        pytest.skip(f"no live Postgres reachable at {settings.database_url}: {exc}")

    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await engine.dispose()


class TestProductRepo:
    async def test_upsert_creates_then_updates_on_conflict(self, db_session):
        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Original title",
        )
        assert product.raw_cost == Decimal("5.00")
        first_id = product.id

        updated = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("7.50"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/b.jpg"],
            raw_title="Original title",
        )
        assert updated.id == first_id
        assert updated.raw_cost == Decimal("7.50")
        assert updated.raw_image_urls == ["https://cdn.example.com/b.jpg"]

    async def test_create_discovered_product_sets_origin_and_creation_flag(self, db_session):
        """
        Module 1 (autonomous product discovery): distinct from
        upsert_ingested_product (the webhook path) -- a discovered
        product doesn't exist on Shopify yet, so needs_shopify_product_creation
        must be True and origin must record where it came from.
        """
        product = await product_repo.create_discovered_product(
            db_session,
            source_product_id="cjdropshipping:CJ999",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Discovered Widget",
            origin="discovery:cjdropshipping",
        )

        assert product.origin == "discovery:cjdropshipping"
        assert product.needs_shopify_product_creation is True
        assert product.status == ProductStatus.PENDING_ENRICHMENT

    async def test_get_by_shopify_product_id_finds_by_real_shopify_id_not_source_product_id(self, db_session):
        """
        Module 6 extension: for a discovery-sourced product,
        source_product_id ("cjdropshipping:CJ999") is our own synthetic
        key -- a real Shopify order's line item reports the real
        Shopify product ID instead, which only lands in
        Product.shopify_product_id once mark_published runs. This lookup
        must match on that column, not source_product_id.
        """
        product = await product_repo.create_discovered_product(
            db_session,
            source_product_id="cjdropshipping:CJ999",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Discovered Widget",
            origin="discovery:cjdropshipping",
        )
        await product_repo.mark_published(db_session, product, shopify_product_id="gid://shopify/Product/12345")

        found = await product_repo.get_by_shopify_product_id(db_session, "gid://shopify/Product/12345")
        assert found is not None
        assert found.id == product.id

        not_found = await product_repo.get_by_shopify_product_id(db_session, "cjdropshipping:CJ999")
        assert not_found is None

    async def test_create_discovered_product_is_idempotent_on_source_product_id(self, db_session):
        first = await product_repo.create_discovered_product(
            db_session,
            source_product_id="cjdropshipping:CJ998",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Discovered Widget",
            origin="discovery:cjdropshipping",
        )
        updated = await product_repo.create_discovered_product(
            db_session,
            source_product_id="cjdropshipping:CJ998",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("6.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/b.jpg"],
            raw_title="Discovered Widget",
            origin="discovery:cjdropshipping",
        )

        assert updated.id == first.id
        assert updated.raw_cost == Decimal("6.00")

    async def test_upsert_ingested_product_defaults_match_webhook_origin(self, db_session):
        """
        Backward-compatibility check: a webhook-sourced product must
        keep its pre-Module-1 defaults exactly -- origin="shopify_webhook",
        needs_shopify_product_creation=False -- so the existing publish
        path (productUpdate) is completely unaffected by this phase.
        """
        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-origin-default-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Webhook Widget",
        )

        assert product.origin == "shopify_webhook"
        assert product.needs_shopify_product_creation is False

    async def test_pipeline_state_transitions(self, db_session):
        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            category=ProductCategory.TOYS,
            raw_cost=Decimal("500"),
            currency="PKR",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Toy car",
        )

        await product_repo.apply_enrichment(
            db_session,
            product,
            title="Remote Control Toy Car",
            bullet_points=["Fast", "Durable", "Fun"],
            seo_search_terms=["toy car", "rc car", "kids toy"],
            requires_full_review=False,
            meta_title="Remote Control Toy Car - Fun for Kids",
            meta_description="A fast, durable remote control toy car built for hours of fun.",
            image_alt_texts=["Red remote control toy car"],
            faqs=[{"question": "What age is this for?", "answer": "Ages 6 and up."}],
        )
        assert product.title == "Remote Control Toy Car"
        assert product.meta_title == "Remote Control Toy Car - Fun for Kids"
        assert product.image_alt_texts == ["Red remote control toy car"]
        assert product.faqs == [{"question": "What age is this for?", "answer": "Ages 6 and up."}]

        await product_repo.apply_pricing(db_session, product, listed_price=Decimal("1450"))
        assert product.listed_price == Decimal("1450")

        await product_repo.mark_published(db_session, product, shopify_product_id="gid://shopify/Product/999")
        assert product.status.value == "active"
        assert product.shopify_product_id == "gid://shopify/Product/999"

    async def test_get_by_id_returns_none_for_missing_row(self, db_session):
        assert await product_repo.get_by_id(db_session, 9_999_999) is None

    async def test_mark_reviewed_sets_a_timestamp_string(self, db_session):
        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-reviewed-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HEALTH,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Health Widget",
        )
        assert product.reviewed_at is None

        await product_repo.mark_reviewed(db_session, product)

        assert product.reviewed_at is not None
        # Stored as an ISO-8601 string (existing column type), not a datetime object.
        assert isinstance(product.reviewed_at, str)
        from datetime import datetime as _datetime

        _datetime.fromisoformat(product.reviewed_at)  # must not raise

    async def test_list_pending_review_returns_only_held_products(self, db_session):
        held = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-pending-review-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HEALTH,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Held Health Widget",
        )
        await product_repo.mark_pending_review(db_session, held)

        not_held = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-pending-review-2",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Not Held Home Widget",
        )

        pending = await product_repo.list_pending_review(db_session, limit=500)
        pending_ids = {p.id for p in pending}

        assert held.id in pending_ids
        assert not_held.id not in pending_ids
        assert all(p.status == ProductStatus.DRAFT for p in pending)

    async def test_list_never_attempted_pending_enrichment_excludes_recent_and_retrying_rows(self, db_session):
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=30)

        never_attempted_but_recent = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-stale-recent-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Just-Created Widget",
        )

        never_attempted_and_stale = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-stale-old-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Lost-Enqueue Widget",
        )
        await db_session.execute(
            text("UPDATE products SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(hours=2), "id": never_attempted_and_stale.id},
        )
        await db_session.refresh(never_attempted_and_stale)

        stale_but_legitimately_retrying = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="repo-test-stale-retrying-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Spend-Cap-Waiting Widget",
        )
        await db_session.execute(
            text("UPDATE products SET created_at = :ts, enrichment_attempts = 1 WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(hours=2), "id": stale_but_legitimately_retrying.id},
        )
        await db_session.refresh(stale_but_legitimately_retrying)

        stale = await product_repo.list_never_attempted_pending_enrichment(db_session, older_than=cutoff, limit=500)
        stale_ids = {p.id for p in stale}

        assert never_attempted_and_stale.id in stale_ids
        assert never_attempted_but_recent.id not in stale_ids
        assert stale_but_legitimately_retrying.id not in stale_ids

    async def test_list_active_discovery_products_excludes_webhook_sourced_and_unpublished(self, db_session):
        """
        Module 1 extension (post-publish lifecycle review): only
        discovery-sourced ACTIVE products with a real Shopify id are in
        scope -- an AutoDS/webhook-sourced ACTIVE product must never be
        touched by this, and an unpublished discovery product has
        nothing live to deactivate yet.
        """
        discovery_active = await product_repo.create_discovered_product(
            db_session,
            source_product_id="lifecycle-discovery-active-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Discovery Widget",
            origin="discovery:cjdropshipping",
        )
        await product_repo.mark_published(
            db_session, discovery_active, shopify_product_id="gid://shopify/Product/lifecycle-1"
        )

        await product_repo.create_discovered_product(
            db_session,
            source_product_id="lifecycle-discovery-unpublished-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Not Yet Published Widget",
            origin="discovery:cjdropshipping",
        )

        webhook_active = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="lifecycle-webhook-active-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Webhook Widget",
        )
        await product_repo.apply_pricing(db_session, webhook_active, listed_price=Decimal("19.99"))
        await product_repo.mark_published(
            db_session, webhook_active, shopify_product_id="gid://shopify/Product/lifecycle-2"
        )

        candidates = await product_repo.list_active_discovery_products(db_session, limit=500)
        candidate_ids = {p.id for p in candidates}

        assert discovery_active.id in candidate_ids
        assert webhook_active.id not in candidate_ids
        assert all(p.origin.startswith("discovery:") for p in candidates)

    async def test_mark_deactivated_underperforming_sets_draft_and_reason(self, db_session):
        product = await product_repo.create_discovered_product(
            db_session,
            source_product_id="lifecycle-deactivate-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Underperforming Widget",
            origin="discovery:cjdropshipping",
        )
        await product_repo.mark_published(db_session, product, shopify_product_id="gid://shopify/Product/lifecycle-3")

        await product_repo.mark_deactivated_underperforming(db_session, product, reason="0 orders after 14+ days live")

        assert product.status == ProductStatus.DRAFT
        assert product.deactivated_reason == "0 orders after 14+ days live"


class TestInventorySync:
    async def _make_active_product(self, db_session, source_product_id: str):
        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id=source_product_id,
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Test Product",
        )
        await product_repo.apply_pricing(db_session, product, listed_price=Decimal("19.99"))
        await product_repo.mark_published(db_session, product, shopify_product_id="gid://shopify/Product/123")
        return product

    async def test_list_active_products_for_sync_excludes_unpublished(self, db_session):
        active = await self._make_active_product(db_session, "inv-sync-active-1")
        await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="inv-sync-pending-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Still pending enrichment",
        )

        candidates = await product_repo.list_active_products_for_sync(db_session, limit=500)
        candidate_ids = {p.id for p in candidates}
        assert active.id in candidate_ids
        assert all(p.status.value == "active" for p in candidates)
        assert all(p.shopify_product_id is not None for p in candidates)

    async def test_apply_inventory_sync_updates_cost_price_stock_and_resets_failures(self, db_session):
        product = await self._make_active_product(db_session, "inv-sync-apply-1")
        await product_repo.record_inventory_sync_failure(db_session, product)
        await product_repo.record_inventory_sync_failure(db_session, product)
        assert product.inventory_sync_consecutive_failures == 2

        synced_at = datetime.now(timezone.utc)
        await product_repo.apply_inventory_sync(
            db_session,
            product,
            new_raw_cost=Decimal("6.50"),
            new_listed_price=Decimal("24.99"),
            is_in_stock=False,
            stock_quantity=0,
            synced_at=synced_at,
        )

        assert product.raw_cost == Decimal("6.50")
        assert product.listed_price == Decimal("24.99")
        assert product.is_in_stock is False
        assert product.supplier_stock_quantity == 0
        assert product.last_inventory_synced_at == synced_at
        assert product.inventory_sync_consecutive_failures == 0

    async def test_apply_inventory_sync_with_no_price_leaves_existing_price_untouched(self, db_session):
        product = await self._make_active_product(db_session, "inv-sync-apply-2")
        original_price = product.listed_price

        await product_repo.apply_inventory_sync(
            db_session,
            product,
            new_raw_cost=Decimal("7.00"),
            new_listed_price=None,
            is_in_stock=True,
            stock_quantity=10,
            synced_at=datetime.now(timezone.utc),
        )

        assert product.listed_price == original_price
        assert product.raw_cost == Decimal("7.00")

    async def test_record_inventory_sync_failure_increments(self, db_session):
        product = await self._make_active_product(db_session, "inv-sync-fail-1")
        assert product.inventory_sync_consecutive_failures == 0

        await product_repo.record_inventory_sync_failure(db_session, product)
        assert product.inventory_sync_consecutive_failures == 1

        await product_repo.record_inventory_sync_failure(db_session, product)
        assert product.inventory_sync_consecutive_failures == 2

    async def test_set_supplier_source_switches_and_resets_failure_count(self, db_session):
        product = await self._make_active_product(db_session, "inv-sync-failover-1")
        await product_repo.record_inventory_sync_failure(db_session, product)
        await product_repo.record_inventory_sync_failure(db_session, product)
        await product_repo.record_inventory_sync_failure(db_session, product)
        assert product.supplier_source == SupplierSource.PRIMARY

        await product_repo.set_supplier_source(db_session, product, source=SupplierSource.BACKUP)

        assert product.supplier_source == SupplierSource.BACKUP
        assert product.inventory_sync_consecutive_failures == 0


class TestOrderRepo:
    async def test_create_order_is_idempotent_on_shopify_order_id(self, db_session):
        first = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-1",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155551234",
            address_line="1 Market St",
            subtotal=Decimal("19.99"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        assert first.status == OrderStatus.PENDING_CONFIRMATION

        second = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-1",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155559999",  # different phone -- should be ignored on conflict
            address_line="different address",
            subtotal=Decimal("1.00"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        assert second.id == first.id
        assert second.customer_phone == "+14155551234"  # unchanged from the first delivery

    async def test_high_risk_hold_sets_status(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03001234567",
            address_line="House 1 Street A",
            subtotal=Decimal("1000"),
            currency="PKR",
            risk_tag=RiskTag.HIGH_RISK_HOLD,
        )
        assert order.status == OrderStatus.HIGH_RISK_HOLD
        assert order.risk_tag == RiskTag.HIGH_RISK_HOLD

    async def test_whatsapp_opt_in_persisted(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-optin",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211234567",
            address_line="House 5 Street 2",
            subtotal=Decimal("800"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
            whatsapp_opt_in=True,
        )
        assert order.whatsapp_opt_in is True

    async def test_get_pending_confirmation_by_phone_matches_normalized(self, db_session):
        await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-phone-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="0300-1112222",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        found = await order_repo.get_pending_confirmation_by_phone(db_session, "923001112222")
        assert found is not None
        assert found.shopify_order_id == "repo-order-phone-1"

    async def test_get_pending_confirmation_by_phone_ignores_resolved_orders(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-phone-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211119999",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_confirmed(db_session, order)
        found = await order_repo.get_pending_confirmation_by_phone(db_session, "03211119999")
        assert found is None

    async def test_mark_confirmed_and_cancelled(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-confirm",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155550000",
            address_line="addr",
            subtotal=Decimal("10"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_confirmed(db_session, order)
        assert order.status == OrderStatus.CONFIRMED

        order2 = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-cancel",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155550001",
            address_line="addr",
            subtotal=Decimal("10"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_cancelled(db_session, order2)
        assert order2.status == OrderStatus.CANCELLED

    async def test_update_last_customer_message_at(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-window",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155550002",
            address_line="addr",
            subtotal=Decimal("10"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        assert order.last_customer_message_at is None
        now = datetime.now(timezone.utc)
        await order_repo.update_last_customer_message_at(db_session, order, at=now)
        assert order.last_customer_message_at is not None

    async def test_mark_rto_recomputes_net_profit(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230000",
            address_line="addr",
            subtotal=Decimal("1000"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.apply_fulfillment_summary(
            db_session, order, fulfillment_group_count=1, estimated_net_profit=Decimal("300.00")
        )

        await order_repo.mark_rto(db_session, order, rto_penalty=Decimal("200"))

        assert order.status == OrderStatus.RTO
        assert order.rto_penalty == Decimal("200")
        assert order.estimated_net_profit == Decimal("100.00")

    async def test_mark_rto_leaves_indeterminate_profit_as_none(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230001",
            address_line="addr",
            subtotal=Decimal("1000"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        # estimated_net_profit was never set (still None, the default) --
        # simulates an order whose cost data was incomplete at Day 15 time.
        await order_repo.mark_rto(db_session, order, rto_penalty=Decimal("200"))
        assert order.status == OrderStatus.RTO
        assert order.rto_penalty == Decimal("200")
        assert order.estimated_net_profit is None

    async def test_apply_courier_waybill_with_quoted_fee(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-waybill-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230002",
            address_line="addr",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        generated_at = datetime.now(timezone.utc)
        await order_repo.apply_courier_waybill(
            db_session,
            order,
            waybill_number="TRX-9988",
            courier_name="trax",
            quoted_fee=Decimal("220.00"),
            generated_at=generated_at,
        )
        assert order.waybill_number == "TRX-9988"
        assert order.courier_name == "trax"
        assert order.courier_fee == Decimal("220.00")
        assert order.courier_waybill_generated_at == generated_at

    async def test_apply_courier_waybill_with_no_quoted_fee_leaves_courier_fee_untouched(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-waybill-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230003",
            address_line="addr",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        assert order.courier_fee is None

        await order_repo.apply_courier_waybill(
            db_session,
            order,
            waybill_number="TRX-9989",
            courier_name="trax",
            quoted_fee=None,
            generated_at=datetime.now(timezone.utc),
        )
        assert order.waybill_number == "TRX-9989"
        assert order.courier_fee is None

    async def _backdate_updated_at(self, db_session, order, *, days_ago: int) -> None:
        """No repo function backdates a timestamp (not a normal business operation) -- raw SQL for this test only."""
        await db_session.execute(
            text("UPDATE orders SET updated_at = :new_updated_at WHERE id = :id"),
            {"new_updated_at": datetime.now(timezone.utc) - timedelta(days=days_ago), "id": order.id},
        )
        await db_session.flush()

    async def test_scrub_expired_order_pii_scrubs_old_terminal_orders(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-pii-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230010",
            address_line="123 Real Street",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_rto(db_session, order, rto_penalty=Decimal("200"))
        await self._backdate_updated_at(db_session, order, days_ago=200)

        scrubbed = await order_repo.scrub_expired_order_pii(db_session, retention_days=180)
        assert scrubbed == 1

        await db_session.refresh(order)
        assert order.customer_phone == "[REDACTED]"
        assert order.address_line == "[REDACTED]"
        # Financial/accounting fields survive the scrub.
        assert order.subtotal == Decimal("1500")
        assert order.rto_penalty == Decimal("200")
        assert order.status == OrderStatus.RTO

    async def test_scrub_leaves_recent_terminal_orders_untouched(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-pii-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230011",
            address_line="456 Real Street",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_rto(db_session, order, rto_penalty=Decimal("200"))
        # No backdating -- this order just became terminal, well within the retention window.

        scrubbed = await order_repo.scrub_expired_order_pii(db_session, retention_days=180)
        assert scrubbed == 0
        assert order.customer_phone == "03211230011"

    async def test_scrub_leaves_active_orders_untouched_regardless_of_age(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-pii-3",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230012",
            address_line="789 Real Street",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        # Still PENDING_CONFIRMATION -- never marked to any terminal status.
        await self._backdate_updated_at(db_session, order, days_ago=400)

        scrubbed = await order_repo.scrub_expired_order_pii(db_session, retention_days=180)
        assert scrubbed == 0
        assert order.customer_phone == "03211230012"

    async def test_scrub_is_idempotent_on_rerun(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-pii-4",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230013",
            address_line="1 Real Street",
            subtotal=Decimal("1500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_cancelled(db_session, order)
        await self._backdate_updated_at(db_session, order, days_ago=200)

        first_run = await order_repo.scrub_expired_order_pii(db_session, retention_days=180)
        assert first_run == 1

        second_run = await order_repo.scrub_expired_order_pii(db_session, retention_days=180)
        assert second_run == 0

    async def test_find_by_normalized_phone_matches_regardless_of_format(self, db_session):
        await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-dsr-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="0300-1234599",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        found = await order_repo.find_by_normalized_phone(db_session, normalized_phone="+923001234599")
        assert len(found) == 1
        assert found[0].shopify_order_id == "repo-order-dsr-1"

    async def test_find_by_normalized_phone_finds_old_and_resolved_orders_too(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-dsr-2",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03001234588",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_rto(db_session, order, rto_penalty=Decimal("200"))
        await self._backdate_updated_at(db_session, order, days_ago=1000)

        # Unlike get_pending_confirmation_by_phone (status-scoped), this
        # must still find a very old, fully-resolved order.
        found = await order_repo.find_by_normalized_phone(db_session, normalized_phone="+923001234588")
        assert len(found) == 1
        assert found[0].status == OrderStatus.RTO

    async def test_erase_order_pii_now_ignores_age_and_status(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-dsr-3",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03001234577",
            address_line="Real Address",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        # Still PENDING_CONFIRMATION, brand new -- erase_order_pii_now
        # itself has no eligibility check (that's the caller's job via
        # app.services.data_subject_requests.decide_order_erasure); it
        # unconditionally does what it's told.
        await order_repo.erase_order_pii_now(db_session, order)
        assert order.customer_phone == "[REDACTED]"
        assert order.address_line == "[REDACTED]"


class TestRtoFinancial:
    async def test_apply_rto_to_order_marks_order_and_blacklists_phone(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-3",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230099",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.apply_fulfillment_summary(
            db_session, order, fulfillment_group_count=1, estimated_net_profit=Decimal("50.00")
        )

        await rto_financial.apply_rto_to_order(db_session, order, rto_penalty=Decimal("200"))

        assert order.status == OrderStatus.RTO
        assert order.estimated_net_profit == Decimal("-150.00")

        phones = await blacklist_repo.get_all_normalized_phones(db_session)
        assert "+923211230099" in phones

    async def test_apply_rto_to_order_increments_repeat_offender(self, db_session):
        order1 = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-4a",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230100",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        order2 = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-4b",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230100",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await rto_financial.apply_rto_to_order(db_session, order1, rto_penalty=Decimal("200"))
        await rto_financial.apply_rto_to_order(db_session, order2, rto_penalty=Decimal("200"))

        result = await db_session.execute(
            text("SELECT rto_count FROM rto_blacklist_entries WHERE normalized_phone = :p"),
            {"p": "+923211230100"},
        )
        assert result.scalar_one() == 2

    async def test_apply_rto_to_order_clips_implausible_penalty_and_alerts(self, db_session):
        """
        Production bar: "every ... financial formula (pricing, RTO
        penalties) has an explicit, testable ceiling." A courier-reported
        figure far outside the plausible range must not be applied as-is
        -- the order/blacklist state is still recorded (the return event
        itself is real), but the financial figure is clipped and a
        CRITICAL alert fired.
        """
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-implausible-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230200",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.apply_fulfillment_summary(
            db_session, order, fulfillment_group_count=1, estimated_net_profit=Decimal("50.00")
        )

        await rto_financial.apply_rto_to_order(db_session, order, rto_penalty=Decimal("50000"))

        assert order.status == OrderStatus.RTO
        # Clipped to the default ceiling (1000), not the raw 50000 reported.
        assert order.rto_penalty == Decimal("1000")
        assert order.estimated_net_profit == Decimal("50.00") - Decimal("1000")

        phones = await blacklist_repo.get_all_normalized_phones(db_session)
        assert "+923211230200" in phones

        alerts = await guardrail_alert_repo.list_recent(db_session, limit=10)
        matching = [a for a in alerts if a.name == "rto_penalty_implausible"]
        assert len(matching) == 1
        assert matching[0].context["reported_rto_penalty"] == "50000"

    async def test_apply_rto_to_order_clips_negative_penalty_to_zero(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-negative-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230300",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.apply_fulfillment_summary(
            db_session, order, fulfillment_group_count=1, estimated_net_profit=Decimal("50.00")
        )

        await rto_financial.apply_rto_to_order(db_session, order, rto_penalty=Decimal("-25"))

        assert order.rto_penalty == Decimal("0")
        assert order.estimated_net_profit == Decimal("50.00")

    async def test_apply_rto_to_order_within_plausible_range_does_not_alert(self, db_session):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id="repo-order-rto-plausible-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="03211230400",
            address_line="addr",
            subtotal=Decimal("500"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )

        await rto_financial.apply_rto_to_order(db_session, order, rto_penalty=Decimal("200"))

        assert order.rto_penalty == Decimal("200")
        alerts = await guardrail_alert_repo.list_recent(db_session, limit=10)
        assert not [a for a in alerts if a.name == "rto_penalty_implausible"]


class TestWhatsAppRepo:
    async def test_log_message_roundtrip(self, db_session):
        entry = await whatsapp_repo.log_message(
            db_session,
            phone="+923001234567",
            direction=MessageDirection.INBOUND,
            body="confirm",
            confidence=0.95,
            routed_to_human=False,
        )
        assert entry.id is not None
        assert entry.direction == MessageDirection.INBOUND
        assert entry.confidence == 0.95

    async def test_get_by_id_returns_the_row(self, db_session):
        entry = await whatsapp_repo.log_message(
            db_session, phone="+923001234567", direction=MessageDirection.INBOUND, body="hi"
        )
        fetched = await whatsapp_repo.get_by_id(db_session, entry.id)
        assert fetched is not None
        assert fetched.id == entry.id

    async def test_get_by_id_returns_none_for_missing_row(self, db_session):
        assert await whatsapp_repo.get_by_id(db_session, 999_999_999) is None

    async def test_mark_ai_answered_flips_routed_to_human_and_sets_answered_by_ai(self, db_session):
        entry = await whatsapp_repo.log_message(
            db_session,
            phone="+923001234567",
            direction=MessageDirection.INBOUND,
            body="when will it arrive?",
            routed_to_human=True,
        )
        assert entry.answered_by_ai is False

        await whatsapp_repo.mark_ai_answered(db_session, entry)

        assert entry.routed_to_human is False
        assert entry.answered_by_ai is True

    async def test_purge_expired_messages_deletes_only_old_rows(self, db_session):
        old_entry = await whatsapp_repo.log_message(
            db_session, phone="+923001234567", direction=MessageDirection.INBOUND, body="old message"
        )
        # Backdate created_at directly -- log_message always writes "now", so
        # simulating an aged row requires bypassing the ORM default. Refresh
        # afterward so the in-memory object's created_at matches the DB,
        # otherwise the ORM-enabled DELETE's identity-map synchronization
        # ("evaluate" strategy) checks the *stale* Python-side attribute
        # against the cutoff and won't realize this object should expunge.
        await db_session.execute(
            text("UPDATE whatsapp_message_logs SET created_at = :ts WHERE id = :id"),
            {"ts": datetime.now(timezone.utc) - timedelta(days=40), "id": old_entry.id},
        )
        await db_session.refresh(old_entry)
        recent_entry = await whatsapp_repo.log_message(
            db_session, phone="+923001234567", direction=MessageDirection.INBOUND, body="recent message"
        )

        deleted_count = await whatsapp_repo.purge_expired_messages(db_session, retention_days=30)
        assert deleted_count >= 1

        # Query the raw row count directly rather than session.get() --
        # sidesteps any remaining ORM identity-map subtlety and asserts
        # what actually matters: the row is gone from the database.
        remaining_count = await db_session.execute(
            text("SELECT COUNT(*) FROM whatsapp_message_logs WHERE id = :id"), {"id": recent_entry.id}
        )
        assert remaining_count.scalar_one() == 1
        purged_count = await db_session.execute(
            text("SELECT COUNT(*) FROM whatsapp_message_logs WHERE id = :id"), {"id": old_entry.id}
        )
        assert purged_count.scalar_one() == 0

    async def test_find_by_normalized_phone_matches_regardless_of_stored_format(self, db_session):
        await whatsapp_repo.log_message(
            db_session, phone="923001234566", direction=MessageDirection.INBOUND, body="hello"
        )
        found = await whatsapp_repo.find_by_normalized_phone(db_session, normalized_phone="+923001234566")
        assert len(found) == 1
        assert found[0].body == "hello"

    async def test_delete_by_normalized_phone_removes_only_matching_messages(self, db_session):
        await whatsapp_repo.log_message(
            db_session, phone="923001234555", direction=MessageDirection.INBOUND, body="from subject"
        )
        other = await whatsapp_repo.log_message(
            db_session, phone="923009999999", direction=MessageDirection.INBOUND, body="from someone else"
        )

        deleted = await whatsapp_repo.delete_by_normalized_phone(db_session, normalized_phone="+923001234555")
        assert deleted == 1

        remaining = await db_session.execute(
            text("SELECT COUNT(*) FROM whatsapp_message_logs WHERE id = :id"), {"id": other.id}
        )
        assert remaining.scalar_one() == 1

    async def test_delete_by_normalized_phone_with_no_match_returns_zero(self, db_session):
        deleted = await whatsapp_repo.delete_by_normalized_phone(db_session, normalized_phone="+923000000000")
        assert deleted == 0

    async def test_list_pending_human_review_excludes_non_flagged_and_resolved_orders(self, db_session):
        pending_order = await order_repo.create_order(
            db_session,
            shopify_order_id="whatsapp-hitl-pending-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="+923001112222",
            address_line="House 1 Street A",
            subtotal=Decimal("1000"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        resolved_order = await order_repo.create_order(
            db_session,
            shopify_order_id="whatsapp-hitl-resolved-1",
            market=MarketLocale.PAKISTAN_DOMESTIC,
            customer_phone="+923001113333",
            address_line="House 2 Street B",
            subtotal=Decimal("1000"),
            currency="PKR",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_confirmed(db_session, resolved_order)

        await whatsapp_repo.log_message(
            db_session,
            order_id=pending_order.id,
            phone=pending_order.customer_phone,
            direction=MessageDirection.INBOUND,
            body="maybe cancel? not sure",
            confidence=0.5,
            routed_to_human=True,
        )
        # Same order, a confident reply that should never show up in the queue.
        await whatsapp_repo.log_message(
            db_session,
            order_id=pending_order.id,
            phone=pending_order.customer_phone,
            direction=MessageDirection.INBOUND,
            body="confirm",
            confidence=0.95,
            routed_to_human=False,
        )
        # Flagged, but the order was already resolved by the time this ran --
        # must not appear in a human's pending queue.
        await whatsapp_repo.log_message(
            db_session,
            order_id=resolved_order.id,
            phone=resolved_order.customer_phone,
            direction=MessageDirection.INBOUND,
            body="ambiguous reply after resolution",
            confidence=0.4,
            routed_to_human=True,
        )

        pending = await whatsapp_repo.list_pending_human_review(db_session, limit=500)

        assert [entry.order_id for entry in pending] == [pending_order.id]
        assert pending[0].body == "maybe cancel? not sure"


class TestOrderLineItemRepo:
    async def _make_order(self, db_session, shopify_order_id: str) -> object:
        return await order_repo.create_order(
            db_session,
            shopify_order_id=shopify_order_id,
            market=MarketLocale.INTERNATIONAL,
            customer_phone="+14155550009",
            address_line="addr",
            subtotal=Decimal("100"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )

    async def test_create_line_items_resolves_cost_from_known_product(self, db_session):
        await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="line-item-known-product",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("7.50"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Known Product",
        )
        order = await self._make_order(db_session, "line-item-order-1")

        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [
                ParsedLineItem(
                    source_product_id="line-item-known-product",
                    vendor="VendorA",
                    quantity=2,
                    unit_price=Decimal("20.00"),
                )
            ],
        )
        assert len(items) == 1
        assert items[0].unit_cost == Decimal("7.50")
        assert items[0].vendor == "VendorA"

    async def test_create_line_items_null_cost_for_unknown_product(self, db_session):
        order = await self._make_order(db_session, "line-item-order-2")

        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [ParsedLineItem(source_product_id="never-ingested", vendor="VendorB", quantity=1, unit_price=Decimal("5.00"))],
        )
        assert items[0].unit_cost is None

    async def test_get_line_items_for_order(self, db_session):
        order = await self._make_order(db_session, "line-item-order-3")
        await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [
                ParsedLineItem(source_product_id="p1", vendor="VendorA", quantity=1, unit_price=Decimal("1.00")),
                ParsedLineItem(source_product_id="p2", vendor="VendorB", quantity=1, unit_price=Decimal("2.00")),
            ],
        )
        fetched = await order_line_item_repo.get_line_items_for_order(db_session, order.id)
        assert len(fetched) == 2

    async def test_apply_fulfillment_summary_persists_on_order(self, db_session):
        order = await self._make_order(db_session, "line-item-order-4")
        await order_repo.apply_fulfillment_summary(
            db_session, order, fulfillment_group_count=2, estimated_net_profit=Decimal("15.50")
        )
        assert order.fulfillment_group_count == 2
        assert order.estimated_net_profit == Decimal("15.50")

    async def test_apply_supplier_order_persists_and_clears_prior_error(self, db_session):
        order = await self._make_order(db_session, "line-item-order-5")
        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [ParsedLineItem(source_product_id="p1", vendor="VendorA", quantity=1, unit_price=Decimal("1.00"))],
        )
        line_item = items[0]
        await order_line_item_repo.mark_supplier_order_failed(db_session, line_item, error="temporary failure")
        assert line_item.supplier_order_error == "temporary failure"

        placed_at = datetime.now(timezone.utc)
        await order_line_item_repo.apply_supplier_order(
            db_session, line_item, supplier_order_id="CJORD-1", placed_at=placed_at
        )

        assert line_item.supplier_order_id == "CJORD-1"
        assert line_item.supplier_order_placed_at == placed_at
        assert line_item.supplier_order_error is None

    async def test_apply_tracking_persists_number_and_carrier(self, db_session):
        order = await self._make_order(db_session, "line-item-order-6")
        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [ParsedLineItem(source_product_id="p1", vendor="VendorA", quantity=1, unit_price=Decimal("1.00"))],
        )
        line_item = items[0]

        await order_line_item_repo.apply_tracking(
            db_session, line_item, tracking_number="TRACK123", tracking_carrier="CJPacket"
        )

        assert line_item.tracking_number == "TRACK123"
        assert line_item.tracking_carrier == "CJPacket"

    async def test_list_line_items_awaiting_tracking_excludes_unplaced_and_already_tracked(self, db_session):
        order = await self._make_order(db_session, "line-item-order-7")
        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [
                ParsedLineItem(source_product_id="p1", vendor="VendorA", quantity=1, unit_price=Decimal("1.00")),
                ParsedLineItem(source_product_id="p2", vendor="VendorA", quantity=1, unit_price=Decimal("1.00")),
                ParsedLineItem(source_product_id="p3", vendor="VendorA", quantity=1, unit_price=Decimal("1.00")),
            ],
        )
        never_placed, placed_untracked, placed_tracked = items

        placed_at = datetime.now(timezone.utc)
        await order_line_item_repo.apply_supplier_order(
            db_session, placed_untracked, supplier_order_id="CJORD-A", placed_at=placed_at
        )
        await order_line_item_repo.apply_supplier_order(
            db_session, placed_tracked, supplier_order_id="CJORD-B", placed_at=placed_at
        )
        await order_line_item_repo.apply_tracking(
            db_session, placed_tracked, tracking_number="TRACK1", tracking_carrier="CJPacket"
        )

        awaiting = await order_line_item_repo.list_line_items_awaiting_tracking(db_session)
        awaiting_ids = {item.id for item in awaiting}

        assert placed_untracked.id in awaiting_ids
        assert never_placed.id not in awaiting_ids
        assert placed_tracked.id not in awaiting_ids

    async def test_count_orders_for_product_counts_distinct_orders_regardless_of_status(self, db_session):
        """Module 1 extension (post-publish lifecycle review): a demand check, not a revenue check -- every order counts, even if later cancelled/RTO'd."""
        order_a = await self._make_order(db_session, "count-orders-a")
        order_b = await self._make_order(db_session, "count-orders-b")
        await order_line_item_repo.create_line_items(
            db_session,
            order_a.id,
            [ParsedLineItem(source_product_id="gid://shopify/Product/count-1", vendor="VendorA", quantity=1, unit_price=Decimal("10.00"))],
        )
        await order_line_item_repo.create_line_items(
            db_session,
            order_b.id,
            [ParsedLineItem(source_product_id="gid://shopify/Product/count-1", vendor="VendorA", quantity=2, unit_price=Decimal("10.00"))],
        )

        count = await order_line_item_repo.count_orders_for_product(db_session, "gid://shopify/Product/count-1")
        assert count == 2

        never_ordered_count = await order_line_item_repo.count_orders_for_product(
            db_session, "gid://shopify/Product/never-ordered"
        )
        assert never_ordered_count == 0


class TestBlacklistRepo:
    async def test_add_or_increment_creates_then_increments(self, db_session):
        entry = await blacklist_repo.add_or_increment(db_session, phone="03001234567", reason="RTO x1")
        assert entry.rto_count == 1

        entry_again = await blacklist_repo.add_or_increment(db_session, phone="+923001234567", reason="RTO x2")
        assert entry_again.id == entry.id
        assert entry_again.rto_count == 2
        assert entry_again.reason == "RTO x2"

    async def test_get_all_normalized_phones(self, db_session):
        await blacklist_repo.add_or_increment(db_session, phone="03111234567", reason="RTO")
        phones = await blacklist_repo.get_all_normalized_phones(db_session)
        assert "+923111234567" in phones


class TestAdCopyRepo:
    async def _make_product(self, db_session, source_product_id: str):
        return await product_repo.upsert_ingested_product(
            db_session,
            source_product_id=source_product_id,
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Test Product",
        )

    async def test_create_ad_copy_roundtrip(self, db_session):
        product = await self._make_product(db_session, "ad-copy-product-1")
        entry = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Fast Wireless Charger",
            body="Charges your phone in under two hours.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
        )
        assert entry.id is not None
        assert entry.compliance_status == AdCopyComplianceStatus.COMPLIANT
        assert entry.rewrite_attempts == 0

    async def test_get_by_product_id_returns_most_recent(self, db_session):
        product = await self._make_product(db_session, "ad-copy-product-2")
        await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="First Draft",
            body="First body text here.",
            compliance_status=AdCopyComplianceStatus.NEEDS_REVIEW,
            rewrite_attempts=3,
        )
        await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Second Draft",
            body="Second body text here.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=1,
        )

        latest = await ad_copy_repo.get_by_product_id(db_session, product.id)
        assert latest is not None
        assert latest.headline == "Second Draft"

    async def test_get_by_product_id_returns_none_when_absent(self, db_session):
        assert await ad_copy_repo.get_by_product_id(db_session, 9_999_999) is None

    async def test_list_pending_review_returns_only_unreviewed_regulated_entries(self, db_session):
        product = await self._make_product(db_session, "ad-copy-product-pending-review-1")

        needs_review = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Regulated Draft",
            body="Awaiting human moderation.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=True,
        )
        not_regulated = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Non-Regulated Draft",
            body="Never needed a human look.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=False,
        )
        already_reviewed = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Already Reviewed Draft",
            body="A human already looked at this one.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=True,
        )
        await ad_copy_repo.mark_reviewed(db_session, already_reviewed)

        pending = await ad_copy_repo.list_pending_review(db_session, limit=500)
        pending_ids = {entry.id for entry in pending}

        assert needs_review.id in pending_ids
        assert not_regulated.id not in pending_ids
        assert already_reviewed.id not in pending_ids

    async def test_mark_reviewed_sets_an_iso_timestamp_string(self, db_session):
        product = await self._make_product(db_session, "ad-copy-product-mark-reviewed-1")
        entry = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Regulated Draft",
            body="Awaiting human moderation.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=True,
        )
        assert entry.reviewed_at is None

        await ad_copy_repo.mark_reviewed(db_session, entry)

        assert entry.reviewed_at is not None
        from datetime import datetime as _datetime

        _datetime.fromisoformat(entry.reviewed_at)  # must not raise

    async def test_list_pending_review_also_includes_needs_review_regardless_of_regulated_flag(self, db_session):
        """
        Distinct from requires_full_review's regulated-category gate:
        NEEDS_REVIEW means the keyword filter itself rejected the draft
        after exhausting rewrite attempts -- this must surface for *any*
        product, not just regulated ones, per AdCopyComplianceStatus's
        own docstring ("a human must write this one").
        """
        product = await self._make_product(db_session, "ad-copy-product-needs-review-1")

        needs_review_non_regulated = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Guaranteed Cure Widget",
            body="This miracle cure never got fixed.",
            compliance_status=AdCopyComplianceStatus.NEEDS_REVIEW,
            rewrite_attempts=3,
            requires_full_review=False,
        )
        compliant_non_regulated = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Fine Widget",
            body="Perfectly compliant copy.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=False,
        )

        pending = await ad_copy_repo.list_pending_review(db_session, limit=500)
        pending_ids = {entry.id for entry in pending}

        assert needs_review_non_regulated.id in pending_ids
        assert compliant_non_regulated.id not in pending_ids

    async def test_rewrite_and_mark_reviewed_updates_text_status_and_timestamp(self, db_session):
        product = await self._make_product(db_session, "ad-copy-product-rewrite-1")
        entry = await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Guaranteed Cure Widget",
            body="This miracle cure still violates.",
            compliance_status=AdCopyComplianceStatus.NEEDS_REVIEW,
            rewrite_attempts=3,
            requires_full_review=False,
        )

        await ad_copy_repo.rewrite_and_mark_reviewed(
            db_session,
            entry,
            headline="Reliable Widget",
            body="Genuinely helpful, compliant copy.",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
        )

        assert entry.headline == "Reliable Widget"
        assert entry.body == "Genuinely helpful, compliant copy."
        assert entry.compliance_status == AdCopyComplianceStatus.COMPLIANT
        assert entry.reviewed_at is not None

        # And it must no longer show up in the pending-review queue.
        pending = await ad_copy_repo.list_pending_review(db_session, limit=500)
        assert entry.id not in {e.id for e in pending}


class TestGuardrailAlertRepo:
    async def test_create_alert_roundtrip(self, db_session):
        entry = await guardrail_alert_repo.create_alert(
            db_session,
            name="ai_daily_spend_cap",
            severity=AlertSeverity.CRITICAL,
            message="AI daily spend cap exceeded: $25.00 >= $25.00",
            context={"spend_so_far": "25.00", "cap": "25.00"},
        )
        assert entry.id is not None
        assert entry.severity == AlertSeverity.CRITICAL
        assert entry.context == {"spend_so_far": "25.00", "cap": "25.00"}

    async def test_list_recent_returns_newest_first(self, db_session):
        await guardrail_alert_repo.create_alert(
            db_session, name="test_alert_ordering", severity=AlertSeverity.WARNING, message="first", context={}
        )
        await guardrail_alert_repo.create_alert(
            db_session, name="test_alert_ordering", severity=AlertSeverity.WARNING, message="second", context={}
        )

        recent = await guardrail_alert_repo.list_recent(db_session, limit=2)
        matching = [a for a in recent if a.name == "test_alert_ordering"]
        assert len(matching) == 2
        assert matching[0].message == "second"
        assert matching[1].message == "first"


class TestDashboardRepo:
    """
    Real committed order/alert data from prior runs is visible to these
    queries too (the db_session fixture's savepoint isolates only what
    THIS test writes, not what's already committed in Postgres from
    other test runs) -- so assertions compare deltas against a baseline
    captured at the top of each test, never an exact absolute count.
    """

    async def test_count_orders_by_status_reflects_newly_created_orders(self, db_session):
        baseline = await dashboard_repo.count_orders_by_status(db_session)

        order1 = await order_repo.create_order(
            db_session,
            shopify_order_id="dashboard-repo-test-1",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="03001234567",
            address_line="Test Address 1",
            subtotal=Decimal("10.00"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_confirmed(db_session, order1)

        order2 = await order_repo.create_order(
            db_session,
            shopify_order_id="dashboard-repo-test-2",
            market=MarketLocale.INTERNATIONAL,
            customer_phone="03001234568",
            address_line="Test Address 2",
            subtotal=Decimal("10.00"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        await order_repo.mark_confirmed(db_session, order2)
        await rto_financial.apply_rto_to_order(db_session, order2, rto_penalty=Decimal("200"))

        after = await dashboard_repo.count_orders_by_status(db_session)

        assert after.get("confirmed", 0) - baseline.get("confirmed", 0) == 1
        assert after.get("rto", 0) - baseline.get("rto", 0) == 1

    async def test_count_recent_alerts_by_severity(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        baseline = await dashboard_repo.count_recent_alerts_by_severity(db_session, since=since)

        await guardrail_alert_repo.create_alert(
            db_session,
            name="test_dashboard_alert",
            severity=AlertSeverity.CRITICAL,
            message="test",
            context={},
        )
        await guardrail_alert_repo.create_alert(
            db_session,
            name="test_dashboard_alert",
            severity=AlertSeverity.WARNING,
            message="test",
            context={},
        )

        after = await dashboard_repo.count_recent_alerts_by_severity(db_session, since=since)

        assert after.get("critical", 0) - baseline.get("critical", 0) == 1
        assert after.get("warning", 0) - baseline.get("warning", 0) == 1

    async def test_count_recent_alerts_excludes_alerts_before_the_window(self, db_session):
        future_since = datetime.now(timezone.utc) + timedelta(minutes=10)

        await guardrail_alert_repo.create_alert(
            db_session,
            name="test_dashboard_alert_excluded",
            severity=AlertSeverity.CRITICAL,
            message="test",
            context={},
        )

        after = await dashboard_repo.count_recent_alerts_by_severity(db_session, since=future_since)
        assert after == {}

    async def test_count_recent_discovered_products_by_origin_reflects_accepted_candidates(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        baseline = await dashboard_repo.count_recent_discovered_products_by_origin(db_session, since=since)

        await product_repo.create_discovered_product(
            db_session,
            source_product_id="dashboard-repo-test-cj-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Dashboard Test Widget",
            origin="discovery:cjdropshipping",
        )
        await product_repo.create_discovered_product(
            db_session,
            source_product_id="dashboard-repo-test-ali-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("3.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/b.jpg"],
            raw_title="Dashboard Test Widget 2",
            origin="discovery:aliexpress",
        )
        # A webhook-sourced product must never be counted here -- only origin starting "discovery:" is.
        await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="dashboard-repo-test-webhook-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/c.jpg"],
            raw_title="Webhook Widget",
        )

        after = await dashboard_repo.count_recent_discovered_products_by_origin(db_session, since=since)

        assert after.get("discovery:cjdropshipping", 0) - baseline.get("discovery:cjdropshipping", 0) == 1
        assert after.get("discovery:aliexpress", 0) - baseline.get("discovery:aliexpress", 0) == 1
        assert "shopify_webhook" not in after

    async def test_count_recent_discovered_products_excludes_products_before_the_window(self, db_session):
        future_since = datetime.now(timezone.utc) + timedelta(minutes=10)

        await product_repo.create_discovered_product(
            db_session,
            source_product_id="dashboard-repo-test-cj-excluded-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Excluded Widget",
            origin="discovery:cjdropshipping",
        )

        after = await dashboard_repo.count_recent_discovered_products_by_origin(db_session, since=future_since)
        assert after == {}

    async def _make_order_with_line_item(self, db_session, shopify_order_id: str):
        order = await order_repo.create_order(
            db_session,
            shopify_order_id=shopify_order_id,
            market=MarketLocale.INTERNATIONAL,
            customer_phone="03001234567",
            address_line="Test Address",
            subtotal=Decimal("10.00"),
            currency="USD",
            risk_tag=RiskTag.CLEAR,
        )
        items = await order_line_item_repo.create_line_items(
            db_session,
            order.id,
            [ParsedLineItem(source_product_id="dashboard-cj-1", vendor="cj", quantity=1, unit_price=Decimal("10.00"))],
        )
        return order, items[0]

    async def test_count_supplier_order_line_items_by_state(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        baseline = await dashboard_repo.count_supplier_order_line_items_by_state(db_session, since=since)

        _, placed_only = await self._make_order_with_line_item(db_session, "dashboard-repo-supplier-1")
        await order_line_item_repo.apply_supplier_order(
            db_session, placed_only, supplier_order_id="CJORD-1", placed_at=datetime.now(timezone.utc)
        )

        _, placed_and_tracked = await self._make_order_with_line_item(db_session, "dashboard-repo-supplier-2")
        await order_line_item_repo.apply_supplier_order(
            db_session, placed_and_tracked, supplier_order_id="CJORD-2", placed_at=datetime.now(timezone.utc)
        )
        await order_line_item_repo.apply_tracking(
            db_session, placed_and_tracked, tracking_number="TRACK1", tracking_carrier="CJPacket"
        )

        _, failed = await self._make_order_with_line_item(db_session, "dashboard-repo-supplier-3")
        await order_line_item_repo.mark_supplier_order_failed(db_session, failed, error="not configured")

        after = await dashboard_repo.count_supplier_order_line_items_by_state(db_session, since=since)

        assert after["placed"] - baseline["placed"] == 2
        assert after["tracked"] - baseline["tracked"] == 1
        assert after["failed"] - baseline["failed"] == 1

    async def test_count_supplier_order_line_items_excludes_before_window(self, db_session):
        future_since = datetime.now(timezone.utc) + timedelta(minutes=10)
        _, item = await self._make_order_with_line_item(db_session, "dashboard-repo-supplier-4")
        await order_line_item_repo.apply_supplier_order(
            db_session, item, supplier_order_id="CJORD-4", placed_at=datetime.now(timezone.utc)
        )

        after = await dashboard_repo.count_supplier_order_line_items_by_state(db_session, since=future_since)
        assert after == {"placed": 0, "tracked": 0, "failed": 0}

    async def test_count_enrichment_failed_products(self, db_session):
        baseline = await dashboard_repo.count_enrichment_failed_products(db_session)

        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="dashboard-repo-enrichment-failed-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Widget",
        )
        await product_repo.mark_enrichment_failed(db_session, product, error="exhausted retries")

        after = await dashboard_repo.count_enrichment_failed_products(db_session)
        assert after - baseline == 1

    async def test_count_pending_review_products(self, db_session):
        baseline = await dashboard_repo.count_pending_review_products(db_session)

        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="dashboard-repo-pending-review-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HEALTH,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Widget",
        )
        await product_repo.mark_pending_review(db_session, product)

        after = await dashboard_repo.count_pending_review_products(db_session)
        assert after - baseline == 1

    async def test_count_pending_review_ad_copy(self, db_session):
        baseline = await dashboard_repo.count_pending_review_ad_copy(db_session)

        product = await product_repo.upsert_ingested_product(
            db_session,
            source_product_id="dashboard-repo-ad-copy-pending-1",
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Widget",
        )
        await ad_copy_repo.create_ad_copy(
            db_session,
            product_id=product.id,
            headline="Headline",
            body="Body",
            compliance_status=AdCopyComplianceStatus.COMPLIANT,
            rewrite_attempts=0,
            requires_full_review=True,
        )

        after = await dashboard_repo.count_pending_review_ad_copy(db_session)
        assert after - baseline == 1

    async def test_count_supplier_order_failures(self, db_session):
        baseline = await dashboard_repo.count_supplier_order_failures(db_session)

        _, item = await self._make_order_with_line_item(db_session, "dashboard-repo-supplier-failures-1")
        await order_line_item_repo.mark_supplier_order_failed(db_session, item, error="not configured")

        after = await dashboard_repo.count_supplier_order_failures(db_session)
        assert after - baseline == 1


class TestWhatsAppRepoDashboardExtension:
    async def test_count_recent_messages_by_direction(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        baseline = await whatsapp_repo.count_recent_messages_by_direction(db_session, since=since)

        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="hi"
        )
        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.OUTBOUND, body="hello back"
        )
        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.OUTBOUND, body="another"
        )

        after = await whatsapp_repo.count_recent_messages_by_direction(db_session, since=since)
        assert after["inbound"] - baseline.get("inbound", 0) == 1
        assert after["outbound"] - baseline.get("outbound", 0) == 2

    async def test_count_recent_messages_excludes_before_window(self, db_session):
        future_since = datetime.now(timezone.utc) + timedelta(minutes=10)
        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="hi"
        )

        after = await whatsapp_repo.count_recent_messages_by_direction(db_session, since=future_since)
        assert after == {}

    async def test_count_recent_routed_to_human(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        baseline = await whatsapp_repo.count_recent_routed_to_human(db_session, since=since)

        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="unclear", routed_to_human=True
        )
        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="confirm", routed_to_human=False
        )

        after = await whatsapp_repo.count_recent_routed_to_human(db_session, since=since)
        assert after - baseline == 1

    async def test_count_recent_ai_answered(self, db_session):
        since = datetime.now(timezone.utc) - timedelta(minutes=1)
        baseline = await whatsapp_repo.count_recent_ai_answered(db_session, since=since)

        answered_entry = await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="when will it arrive?"
        )
        await whatsapp_repo.mark_ai_answered(db_session, answered_entry)
        await whatsapp_repo.log_message(
            db_session, phone="03001234567", direction=MessageDirection.INBOUND, body="confirm"
        )

        after = await whatsapp_repo.count_recent_ai_answered(db_session, since=since)
        assert after - baseline == 1


class TestProductAttributeRepo:
    async def _make_product(self, db_session, source_product_id: str):
        return await product_repo.upsert_ingested_product(
            db_session,
            source_product_id=source_product_id,
            market=MarketLocale.INTERNATIONAL,
            category=ProductCategory.HOME,
            raw_cost=Decimal("5.00"),
            currency="USD",
            raw_image_urls=["https://cdn.example.com/a.jpg"],
            raw_title="Test Product",
        )

    async def test_save_attribute_value_creates_then_upserts_on_conflict(self, db_session):
        product = await self._make_product(db_session, "attr-product-1")

        created = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="material",
            value="Bamboo Wood",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.99,
            ai_model="gemini-3.5-flash",
            written_to_shopify=True,
        )
        assert created.id is not None
        assert created.value == "Bamboo Wood"

        updated = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="material",
            value="100% Bamboo Wood",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.97,
            ai_model="gemini-3.5-flash",
            written_to_shopify=True,
        )

        assert updated.id == created.id  # same row, upserted -- not a duplicate
        assert updated.value == "100% Bamboo Wood"
        assert updated.confidence == 0.97

        all_rows = await product_attribute_repo.list_by_product(db_session, product.id)
        assert len(all_rows) == 1

    async def test_get_by_product_and_key_returns_none_when_absent(self, db_session):
        product = await self._make_product(db_session, "attr-product-2")
        assert await product_attribute_repo.get_by_product_and_key(db_session, product_id=product.id, attribute_key="color") is None

    async def test_list_pending_human_review_excludes_written_and_non_flagged_rows(self, db_session):
        product = await self._make_product(db_session, "attr-product-3")

        pending = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="safety_certifications",
            value="CE certified",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.93,
            requires_human_review=True,
            written_to_shopify=False,
        )
        already_written = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="material",
            value="Bamboo Wood",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.99,
            written_to_shopify=True,
            requires_human_review=False,
        )
        not_flagged = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="care_instructions",
            value="Hand wash only",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.6,
            written_to_shopify=False,
            requires_human_review=False,
        )

        pending_rows = await product_attribute_repo.list_pending_human_review(db_session, limit=500)
        pending_ids = {row.id for row in pending_rows}

        assert pending.id in pending_ids
        assert already_written.id not in pending_ids
        assert not_flagged.id not in pending_ids

    async def test_mark_written_to_shopify_clears_review_flag(self, db_session):
        product = await self._make_product(db_session, "attr-product-4")
        row = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="color",
            value="Black",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CATEGORY_METAFIELD,
            confidence=0.72,
            requires_human_review=True,
            written_to_shopify=False,
        )

        await product_attribute_repo.mark_written_to_shopify(db_session, row)

        assert row.written_to_shopify is True
        assert row.requires_human_review is False

    async def test_delete_attribute_value_removes_the_row(self, db_session):
        product = await self._make_product(db_session, "attr-product-5")
        row = await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="pattern",
            value="Striped",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.55,
            requires_human_review=True,
        )

        await product_attribute_repo.delete_attribute_value(db_session, row)

        assert await product_attribute_repo.get_by_product_and_key(db_session, product_id=product.id, attribute_key="pattern") is None

    async def test_get_quality_stats_reflects_supplier_ai_and_review_counts(self, db_session):
        product = await self._make_product(db_session, "attr-product-6")
        baseline = await product_attribute_repo.get_quality_stats(db_session)

        await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="color",
            value="Red",
            source=AttributeSource.SUPPLIER,
            write_path=AttributeWritePath.CATEGORY_METAFIELD,
            written_to_shopify=True,
        )
        await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="material",
            value="Cotton",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.95,
            written_to_shopify=True,
        )
        await product_attribute_repo.save_attribute_value(
            db_session,
            product_id=product.id,
            attribute_key="safety_certifications",
            value="CE certified",
            source=AttributeSource.AI,
            write_path=AttributeWritePath.CUSTOM_METAFIELD,
            confidence=0.80,
            requires_human_review=True,
            written_to_shopify=False,
        )

        stats = await product_attribute_repo.get_quality_stats(db_session)

        assert stats["total_attributes"] - baseline["total_attributes"] == 3
        assert stats["filled_from_supplier"] - baseline["filled_from_supplier"] == 1
        assert stats["filled_by_ai"] - baseline["filled_by_ai"] == 2
        assert stats["written_to_shopify"] - baseline["written_to_shopify"] == 2
        assert stats["pending_human_review"] - baseline["pending_human_review"] == 1
