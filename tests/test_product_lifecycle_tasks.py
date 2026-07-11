"""
Tests the Module 1 extension post-publish lifecycle review task
orchestration by monkeypatching the repository layer, ShopifyPublisher,
and the alerting module -- same "fake the I/O boundary" approach as
test_supplier_order_tasks.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.integrations.shopify_admin import ShopifyAdminError
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import product_lifecycle_tasks as tasks_module


def _product(**overrides) -> Product:
    defaults = dict(
        id=5,
        source_product_id="cjdropshipping:CJ123",
        shopify_product_id="gid://shopify/Product/999",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        status=ProductStatus.ACTIVE,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=[],
        raw_title="Widget",
        origin="discovery:cjdropshipping",
        # Relative to real wall-clock time -- the task under test calls
        # datetime.now(timezone.utc) itself (no injectable clock), so
        # these must be offsets from the actual current time, not a
        # fixed date this test picks.
        created_at=datetime.now(timezone.utc) - timedelta(days=30),
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    shopify_store_domain = "test-store.myshopify.com"
    shopify_admin_api_token = "shpat_test"
    shopify_admin_api_version = "2025-01"
    shopify_admin_token_bucket_capacity = 40
    shopify_admin_token_bucket_refill_per_second = 2.0
    product_lifecycle_review_after_days = 14
    product_lifecycle_min_orders_required = 1


class _FakeRedisClient:
    async def aclose(self):
        pass


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        pass


class _FakeEngine:
    async def dispose(self):
        pass


@pytest.fixture(autouse=True)
def _wire_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())
    monkeypatch.setattr(tasks_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())

    deactivated = []

    async def fake_mark_deactivated_underperforming(session, product, **kwargs):
        deactivated.append({"product_id": product.id, **kwargs})

    monkeypatch.setattr(
        tasks_module.product_repo, "mark_deactivated_underperforming", fake_mark_deactivated_underperforming
    )

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return {"deactivated": deactivated, "alerts": alerts}


def _wire_products(monkeypatch, products):
    async def fake_list_active_discovery_products(session, **kwargs):
        return products

    monkeypatch.setattr(tasks_module.product_repo, "list_active_discovery_products", fake_list_active_discovery_products)


def _wire_order_counts(monkeypatch, counts_by_shopify_id: dict):
    async def fake_count_orders_for_product(session, shopify_product_id):
        return counts_by_shopify_id.get(shopify_product_id, 0)

    monkeypatch.setattr(tasks_module.order_line_item_repo, "count_orders_for_product", fake_count_orders_for_product)


def _wire_publisher(monkeypatch, *, calls: list, error: Exception | None = None):
    class _FakePublisher:
        def __init__(self, *a, **kw):
            pass

        async def set_availability(self, **kwargs):
            calls.append(kwargs)
            if error is not None:
                raise error

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)


def test_not_configured_returns_zero(monkeypatch, _wire_common):
    class _NoCredsSettings(_FakeSettings):
        shopify_store_domain = None
        shopify_admin_api_token = None

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _NoCredsSettings())

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())
    assert deactivated == 0


def test_no_active_discovery_products_returns_zero(monkeypatch, _wire_common):
    _wire_products(monkeypatch, [])

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())
    assert deactivated == 0


def test_underperforming_product_is_deactivated_and_alerted(monkeypatch, _wire_common):
    product = _product()
    _wire_products(monkeypatch, [product])
    _wire_order_counts(monkeypatch, {})  # zero orders

    publisher_calls = []
    _wire_publisher(monkeypatch, calls=publisher_calls)

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())

    assert deactivated == 1
    assert publisher_calls == [{"shopify_product_id": "gid://shopify/Product/999", "is_available": False}]
    assert _wire_common["deactivated"][0]["product_id"] == 5
    assert "0 order(s)" in _wire_common["deactivated"][0]["reason"]
    assert any(a["name"] == "product_deactivated_underperforming" for a in _wire_common["alerts"])


def test_performing_product_is_left_alone(monkeypatch, _wire_common):
    product = _product()
    _wire_products(monkeypatch, [product])
    _wire_order_counts(monkeypatch, {"gid://shopify/Product/999": 5})

    publisher_calls = []
    _wire_publisher(monkeypatch, calls=publisher_calls)

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())

    assert deactivated == 0
    assert publisher_calls == []
    assert _wire_common["deactivated"] == []


def test_too_new_product_is_left_alone_even_with_zero_orders(monkeypatch, _wire_common):
    product = _product(created_at=datetime.now(timezone.utc) - timedelta(days=2))
    _wire_products(monkeypatch, [product])
    _wire_order_counts(monkeypatch, {})

    publisher_calls = []
    _wire_publisher(monkeypatch, calls=publisher_calls)

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())

    assert deactivated == 0
    assert publisher_calls == []


def test_shopify_deactivation_failure_is_alerted_and_not_marked(monkeypatch, _wire_common):
    product = _product()
    _wire_products(monkeypatch, [product])
    _wire_order_counts(monkeypatch, {})

    publisher_calls = []
    _wire_publisher(monkeypatch, calls=publisher_calls, error=ShopifyAdminError("no such product"))

    deactivated = asyncio.run(tasks_module._review_underperforming_products_async())

    assert deactivated == 0
    assert _wire_common["deactivated"] == []
    assert any(a["name"] == "product_lifecycle_deactivation_failed" for a in _wire_common["alerts"])
