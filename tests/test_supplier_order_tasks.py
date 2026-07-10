"""
Tests the Module 6 extension supplier-order-placement task orchestration
by monkeypatching the repository layer, the CJdropshipping client, and
the alerting module -- same "fake the I/O boundary" approach as
test_courier_tasks.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.integrations.trend_providers import SupplierOrderError, SupplierOrderResult
from app.models.order import Order, OrderStatus
from app.models.order_line_item import OrderLineItem
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services.fraud import RiskTag
from app.tasks import supplier_order_tasks as tasks_module


def _order(**overrides) -> Order:
    defaults = dict(
        id=1,
        shopify_order_id="900123",
        market=MarketLocale.PAKISTAN_DOMESTIC,
        status=OrderStatus.CONFIRMED,
        risk_tag=RiskTag.CLEAR,
        customer_phone="03001234567",
        address_line="House 1 Street 2",
        subtotal=Decimal("1500"),
        currency="PKR",
        customer_name="Jane Doe",
        shipping_city="Karachi",
        shipping_country_code="PK",
        shipping_postal_code="74200",
    )
    defaults.update(overrides)
    return Order(**defaults)


def _line_item(**overrides) -> OrderLineItem:
    defaults = dict(
        id=10,
        order_id=1,
        source_product_id="gid://shopify/Product/999",
        vendor="cjdropshipping",
        quantity=2,
        unit_price=Decimal("10.00"),
        unit_cost=Decimal("5.00"),
        supplier_order_id=None,
    )
    defaults.update(overrides)
    return OrderLineItem(**defaults)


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
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    cjdropshipping_api_base_url = "https://cj.example.com/api"
    cjdropshipping_api_key = "test-key"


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

    placed = {}
    failed = {}

    async def fake_apply_supplier_order(session, line_item, **kwargs):
        placed.update(kwargs)

    async def fake_mark_supplier_order_failed(session, line_item, **kwargs):
        failed.update(kwargs)

    monkeypatch.setattr(tasks_module.order_line_item_repo, "apply_supplier_order", fake_apply_supplier_order)
    monkeypatch.setattr(
        tasks_module.order_line_item_repo, "mark_supplier_order_failed", fake_mark_supplier_order_failed
    )

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return {"placed": placed, "failed": failed, "alerts": alerts}


def _wire_order_and_line_items(monkeypatch, order, line_items):
    async def fake_get_by_id(session, order_id):
        return order

    async def fake_get_line_items(session, order_id):
        return line_items

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)
    monkeypatch.setattr(tasks_module.order_line_item_repo, "get_line_items_for_order", fake_get_line_items)


def _wire_product_lookup(monkeypatch, products_by_shopify_id: dict):
    async def fake_get_by_shopify_product_id(session, shopify_product_id):
        return products_by_shopify_id.get(shopify_product_id)

    monkeypatch.setattr(tasks_module.product_repo, "get_by_shopify_product_id", fake_get_by_shopify_product_id)


def test_order_not_found_is_a_noop(monkeypatch, _wire_common):
    async def fake_get_by_id(session, order_id):
        return None

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)
    asyncio.run(tasks_module._place_supplier_orders_for_order_async(999))

    assert _wire_common["placed"] == {}


def test_no_line_items_is_a_noop(monkeypatch, _wire_common):
    _wire_order_and_line_items(monkeypatch, _order(), [])
    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"] == {}


def test_non_cjdropshipping_origin_is_skipped(monkeypatch, _wire_common):
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(
        monkeypatch, {"gid://shopify/Product/999": _product(origin="shopify_webhook")}
    )

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"] == {}
    assert _wire_common["failed"] == {}


def test_unresolved_product_is_skipped(monkeypatch, _wire_common):
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(monkeypatch, {})

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"] == {}
    assert _wire_common["failed"] == {}


def test_already_placed_line_item_is_skipped(monkeypatch, _wire_common):
    line_item = _line_item(supplier_order_id="CJORD-EXISTING")
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"] == {}


def test_missing_shipping_fields_marks_failed_and_alerts(monkeypatch, _wire_common):
    line_item = _line_item()
    order = _order(shipping_city=None)
    _wire_order_and_line_items(monkeypatch, order, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert "shipping_city" in _wire_common["failed"]["error"]
    assert any(a["name"] == "supplier_order_placement_failed" for a in _wire_common["alerts"])


def test_cjdropshipping_not_configured_marks_failed(monkeypatch, _wire_common):
    class _NoCredsSettings(_FakeSettings):
        cjdropshipping_api_base_url = None
        cjdropshipping_api_key = None

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _NoCredsSettings())
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert "not configured" in _wire_common["failed"]["error"]


def test_supplier_order_error_marks_failed_and_alerts(monkeypatch, _wire_common):
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    class _FakeClient:
        async def place_order(self, **kwargs):
            raise SupplierOrderError("supplier rejected the order")

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeClient())

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["failed"]["error"] == "supplier rejected the order"
    assert any(a["name"] == "supplier_order_placement_failed" for a in _wire_common["alerts"])


def test_successful_placement_applies_supplier_order_id(monkeypatch, _wire_common):
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    captured_kwargs = {}

    class _FakeClient:
        async def place_order(self, **kwargs):
            captured_kwargs.update(kwargs)
            return SupplierOrderResult(supplier_order_id="CJORD-1")

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeClient())

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"]["supplier_order_id"] == "CJORD-1"
    assert isinstance(_wire_common["placed"]["placed_at"], datetime)
    assert _wire_common["placed"]["placed_at"].tzinfo is not None
    assert captured_kwargs["source_product_id"] == "CJ123"  # the "cjdropshipping:" prefix is stripped
    assert captured_kwargs["quantity"] == 2
    assert captured_kwargs["shipping_name"] == "Jane Doe"
    assert captured_kwargs["shipping_city"] == "Karachi"
