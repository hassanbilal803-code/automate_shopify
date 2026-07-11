"""
Tests the Module 6 extension supplier-order-placement task orchestration
by monkeypatching the repository layer, the CJdropshipping client, and
the alerting module -- same "fake the I/O boundary" approach as
test_courier_tasks.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.integrations.shopify_admin import ShopifyAdminError
from app.integrations.trend_providers import (
    SupplierOrderError,
    SupplierOrderResult,
    SupplierOrderStatus,
    SupplierOrderStatusResult,
)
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
    redis_url = "redis://localhost:6379/0"
    cjdropshipping_api_base_url = "https://cj.example.com/api"
    cjdropshipping_api_key = "test-key"
    aliexpress_api_base_url = None
    aliexpress_api_key = None
    a1688_api_base_url = None
    a1688_app_key = None
    a1688_app_secret = None
    cny_to_usd_rate = 0.14
    shopify_store_domain = "test-store.myshopify.com"
    shopify_admin_api_token = "shpat_test"
    shopify_admin_api_version = "2025-01"
    whatsapp_app_secret = "test-secret"
    whatsapp_phone_number_id = "123"
    whatsapp_access_token = "test-token"
    whatsapp_api_version = "v19.0"
    whatsapp_confirm_template_name = "order_confirmation_cod"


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


def test_non_discovery_origin_is_skipped(monkeypatch, _wire_common):
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(
        monkeypatch, {"gid://shopify/Product/999": _product(origin="shopify_webhook")}
    )

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"] == {}
    assert _wire_common["failed"] == {}


def test_unsupported_provider_origin_marks_failed_and_alerts_distinctly(monkeypatch, _wire_common):
    """Temu/Etsy/Amazon PA-API/Alibaba/TikTok Shop have no real order-placement API -- a genuine capability gap, not a config issue."""
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(
        monkeypatch, {"gid://shopify/Product/999": _product(origin="discovery:temu", source_product_id="temu:T1")}
    )

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert "no order-placement API" in _wire_common["failed"]["error"]
    assert any(a["name"] == "supplier_order_placement_unsupported" for a in _wire_common["alerts"])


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


def test_aliexpress_origin_routes_to_aliexpress_client(monkeypatch, _wire_common):
    class _AliexpressEnabledSettings(_FakeSettings):
        aliexpress_api_base_url = "https://ali.example.com/api"
        aliexpress_api_key = "ali-key"

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _AliexpressEnabledSettings())
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(
        monkeypatch,
        {"gid://shopify/Product/999": _product(origin="discovery:aliexpress", source_product_id="aliexpress:ALI1")},
    )

    captured_kwargs = {}

    class _FakeAliExpressClient:
        async def place_order(self, **kwargs):
            captured_kwargs.update(kwargs)
            return SupplierOrderResult(supplier_order_id="ALIORD-1")

    monkeypatch.setattr(tasks_module, "AliExpressClient", lambda **kwargs: _FakeAliExpressClient())

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"]["supplier_order_id"] == "ALIORD-1"
    assert captured_kwargs["source_product_id"] == "ALI1"  # the "aliexpress:" prefix is stripped


def test_1688_origin_routes_to_a1688_client(monkeypatch, _wire_common):
    class _A1688EnabledSettings(_FakeSettings):
        a1688_api_base_url = "https://gw.open.1688.com/openapi"
        a1688_app_key = "1688-app-key"
        a1688_app_secret = "1688-app-secret"

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _A1688EnabledSettings())
    line_item = _line_item()
    _wire_order_and_line_items(monkeypatch, _order(), [line_item])
    _wire_product_lookup(
        monkeypatch,
        {"gid://shopify/Product/999": _product(origin="discovery:1688", source_product_id="1688:OFFER1")},
    )

    captured_kwargs = {}

    class _FakeA1688Client:
        async def place_order(self, **kwargs):
            captured_kwargs.update(kwargs)
            return SupplierOrderResult(supplier_order_id="1688ORD-1")

    monkeypatch.setattr(tasks_module, "A1688Client", lambda **kwargs: _FakeA1688Client())

    asyncio.run(tasks_module._place_supplier_orders_for_order_async(1))

    assert _wire_common["placed"]["supplier_order_id"] == "1688ORD-1"
    assert captured_kwargs["source_product_id"] == "OFFER1"  # the "1688:" prefix is stripped


# --- sync_supplier_tracking_numbers ------------------------------------


class _FakeRedisClient:
    async def aclose(self):
        pass


@pytest.fixture
def _wire_tracking_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())
    monkeypatch.setattr(tasks_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())

    import app.integrations.shopify_admin as shopify_admin_module

    async def _always_allow(*a, **kw):
        return True

    monkeypatch.setattr(shopify_admin_module, "try_consume", _always_allow)

    tracked = {}

    async def fake_apply_tracking(session, line_item, **kwargs):
        tracked.update(kwargs)
        line_item.tracking_number = kwargs["tracking_number"]
        line_item.tracking_carrier = kwargs["tracking_carrier"]

    monkeypatch.setattr(tasks_module.order_line_item_repo, "apply_tracking", fake_apply_tracking)

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    whatsapp_logged = []

    async def fake_log_message(session, **kwargs):
        whatsapp_logged.append(kwargs)

    monkeypatch.setattr(tasks_module.whatsapp_repo, "log_message", fake_log_message)

    return {"tracked": tracked, "alerts": alerts, "whatsapp_logged": whatsapp_logged}


def _wire_line_items_awaiting(monkeypatch, line_items):
    async def fake_list_awaiting(session):
        return line_items

    monkeypatch.setattr(tasks_module.order_line_item_repo, "list_line_items_awaiting_tracking", fake_list_awaiting)


def _wire_order_for_tracking(monkeypatch, order):
    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)


def test_not_configured_returns_zero_and_does_nothing(monkeypatch, _wire_tracking_common):
    class _NoCredsSettings(_FakeSettings):
        cjdropshipping_api_base_url = None
        cjdropshipping_api_key = None

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _NoCredsSettings())

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())
    assert synced == 0


def test_no_line_items_awaiting_returns_zero(monkeypatch, _wire_tracking_common):
    _wire_line_items_awaiting(monkeypatch, [])
    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())
    assert synced == 0


def test_not_yet_shipped_is_skipped(monkeypatch, _wire_tracking_common):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    class _FakeClient:
        async def get_order_status(self, supplier_order_id):
            return SupplierOrderStatusResult(status=SupplierOrderStatus.PLACED, tracking_number=None, tracking_carrier=None)

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeClient())

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 0
    assert _wire_tracking_common["tracked"] == {}


def test_status_check_error_is_skipped_not_raised(monkeypatch, _wire_tracking_common):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    class _FakeClient:
        async def get_order_status(self, supplier_order_id):
            raise SupplierOrderError("supplier lookup failed")

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeClient())

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())
    assert synced == 0


def test_shipped_applies_tracking_pushes_to_shopify_and_notifies_within_session_window(
    monkeypatch, _wire_tracking_common
):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})
    order = _order(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=1))
    _wire_order_for_tracking(monkeypatch, order)

    class _FakeCJClient:
        async def get_order_status(self, supplier_order_id):
            return SupplierOrderStatusResult(
                status=SupplierOrderStatus.SHIPPED, tracking_number="TRACK123", tracking_carrier="CJPacket"
            )

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeCJClient())

    shopify_calls = []

    class _FakePublisher:
        def __init__(self, *a, **kw):
            pass

        async def add_fulfillment_tracking(self, **kwargs):
            shopify_calls.append(kwargs)

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    sent_messages = []

    class _FakeWhatsAppClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            sent_messages.append((phone, body))

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeWhatsAppClient)

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 1
    assert _wire_tracking_common["tracked"]["tracking_number"] == "TRACK123"
    assert shopify_calls[0]["shopify_order_id"] == order.shopify_order_id
    assert shopify_calls[0]["tracking_number"] == "TRACK123"
    assert len(sent_messages) == 1
    assert "TRACK123" in sent_messages[0][1]
    assert len(_wire_tracking_common["whatsapp_logged"]) == 1


def test_shipped_outside_session_window_alerts_instead_of_sending(monkeypatch, _wire_tracking_common):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})
    order = _order(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=48))
    _wire_order_for_tracking(monkeypatch, order)

    class _FakeCJClient:
        async def get_order_status(self, supplier_order_id):
            return SupplierOrderStatusResult(
                status=SupplierOrderStatus.SHIPPED, tracking_number="TRACK123", tracking_carrier="CJPacket"
            )

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeCJClient())

    class _FakePublisher:
        def __init__(self, *a, **kw):
            pass

        async def add_fulfillment_tracking(self, **kwargs):
            pass

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    def _boom(*a, **kw):
        raise AssertionError("WhatsAppClient should not be constructed outside the session window")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _boom)

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 1  # tracking itself was still applied
    assert any(a["name"] == "whatsapp_tracking_notify_outside_session_window" for a in _wire_tracking_common["alerts"])


def test_shopify_push_failure_still_notifies_customer_and_alerts(monkeypatch, _wire_tracking_common):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})
    order = _order(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=1))
    _wire_order_for_tracking(monkeypatch, order)

    class _FakeCJClient:
        async def get_order_status(self, supplier_order_id):
            return SupplierOrderStatusResult(
                status=SupplierOrderStatus.SHIPPED, tracking_number="TRACK123", tracking_carrier="CJPacket"
            )

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", lambda **kwargs: _FakeCJClient())

    class _FakePublisher:
        def __init__(self, *a, **kw):
            pass

        async def add_fulfillment_tracking(self, **kwargs):
            raise ShopifyAdminError("no open fulfillment orders")

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    sent_messages = []

    class _FakeWhatsAppClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            sent_messages.append((phone, body))

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeWhatsAppClient)

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 1
    assert len(sent_messages) == 1
    assert any(a["name"] == "supplier_tracking_shopify_push_failed" for a in _wire_tracking_common["alerts"])


def test_tracking_sync_routes_to_aliexpress_client(monkeypatch, _wire_tracking_common):
    """The tracking-sync half must route by the line item's product origin too, not just the placement half."""

    class _AliexpressEnabledSettings(_FakeSettings):
        aliexpress_api_base_url = "https://ali.example.com/api"
        aliexpress_api_key = "ali-key"

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _AliexpressEnabledSettings())
    line_item = _line_item(supplier_order_id="ALIORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(
        monkeypatch,
        {"gid://shopify/Product/999": _product(origin="discovery:aliexpress", source_product_id="aliexpress:ALI1")},
    )
    order = _order(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=1))
    _wire_order_for_tracking(monkeypatch, order)

    class _FakeAliExpressClient:
        async def get_order_status(self, supplier_order_id):
            assert supplier_order_id == "ALIORD-1"
            return SupplierOrderStatusResult(
                status=SupplierOrderStatus.SHIPPED, tracking_number="TRACKALI1", tracking_carrier="AliExpress Standard Shipping"
            )

    monkeypatch.setattr(tasks_module, "AliExpressClient", lambda **kwargs: _FakeAliExpressClient())

    class _FakePublisher:
        def __init__(self, *a, **kw):
            pass

        async def add_fulfillment_tracking(self, **kwargs):
            pass

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)

    class _FakeWhatsAppClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            pass

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeWhatsAppClient)

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 1
    assert _wire_tracking_common["tracked"]["tracking_number"] == "TRACKALI1"


def test_tracking_sync_skips_line_item_whose_product_is_unresolved(monkeypatch, _wire_tracking_common):
    line_item = _line_item(supplier_order_id="CJORD-1")
    _wire_line_items_awaiting(monkeypatch, [line_item])
    _wire_product_lookup(monkeypatch, {})

    synced = asyncio.run(tasks_module._sync_supplier_tracking_numbers_async())

    assert synced == 0
    assert _wire_tracking_common["tracked"] == {}
