"""
Tests the Day 11 inventory sync task orchestration by monkeypatching the
repository layer, the supplier client, the Shopify publisher, and the
Redis token bucket -- same "fake the I/O boundary" approach used for the
product pipeline / ad copy task tests.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from app.models.product import Product, ProductStatus, SupplierSource
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services.inventory_sync import SupplierSnapshot
from app.tasks import inventory_sync_tasks as tasks_module


def _product(**overrides) -> Product:
    defaults = dict(
        id=1,
        source_product_id="123",
        shopify_product_id="gid://shopify/Product/123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.HOME,
        status=ProductStatus.ACTIVE,
        raw_cost=Decimal("10.00"),
        currency="USD",
        raw_image_urls=[],
        listed_price=Decimal("34.99"),
        is_in_stock=True,
        supplier_stock_quantity=50,
        inventory_sync_consecutive_failures=0,
        supplier_source=SupplierSource.PRIMARY,
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    autods_api_base_url = "https://autods.example.com"
    autods_api_key = "autods-key"
    backup_supplier_api_base_url = "https://backup.example.com"
    backup_supplier_api_key = "backup-key"
    inventory_sync_max_consecutive_failures = 3
    inventory_sync_token_bucket_capacity = 5
    inventory_sync_token_bucket_refill_per_second = 1.0
    supplier_cost_change_max_multiple = 5.0
    domestic_default_courier_fee_pkr = 200.0
    domestic_cost_multiplier = 2.2
    domestic_rto_buffer_pkr = 250.0
    domestic_rounding_increment_pkr = 50
    intl_cost_multiplier = 3.0
    intl_flat_fee_usd = 4.99
    shopify_store_domain = "test-store.myshopify.com"
    shopify_admin_api_token = "shpat_test"
    shopify_admin_api_version = "2025-01"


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


class _FakeRedisClient:
    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def _wire_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())
    monkeypatch.setattr(tasks_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())
    # Always allow through the throttle unless a test overrides it.
    monkeypatch.setattr(tasks_module, "try_consume", _fake_allow)

    applied = {}

    async def fake_apply_inventory_sync(session, product, **kwargs):
        applied.update(kwargs)

    monkeypatch.setattr(tasks_module.product_repo, "apply_inventory_sync", fake_apply_inventory_sync)

    import app.services.alerting as alerting_module

    async def fake_create_alert(session, **kwargs):
        pass

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return applied


async def _fake_allow(*a, **kw):
    return True


async def _fake_deny(*a, **kw):
    return False


def _wire_product(monkeypatch, product):
    async def fake_get_by_id(session, product_id):
        return product

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)


def _wire_supplier_snapshot(monkeypatch, snapshot=None, *, error=None):
    class _FakeClient:
        async def fetch_snapshot(self, source_product_id):
            if error is not None:
                raise error
            return snapshot

    monkeypatch.setattr(tasks_module, "_build_supplier_client", lambda settings, *, source: _FakeClient())


def _wire_shopify_publisher(monkeypatch, *, price_calls=None, availability_calls=None, error=None):
    price_calls = price_calls if price_calls is not None else []
    availability_calls = availability_calls if availability_calls is not None else []

    class _FakePublisher:
        def __init__(self, settings, *, redis_client=None):
            pass

        async def update_price(self, *, shopify_product_id, listed_price, cost=None):
            if error is not None:
                raise error
            price_calls.append((shopify_product_id, listed_price, cost))

        async def set_availability(self, *, shopify_product_id, is_available):
            if error is not None:
                raise error
            availability_calls.append((shopify_product_id, is_available))

    monkeypatch.setattr(tasks_module, "ShopifyPublisher", _FakePublisher)
    return price_calls, availability_calls


def test_product_not_found_is_a_noop(monkeypatch, _wire_common):
    async def fake_get_by_id(session, product_id):
        return None

    monkeypatch.setattr(tasks_module.product_repo, "get_by_id", fake_get_by_id)
    asyncio.run(tasks_module._sync_single_product_async(999))
    assert _wire_common == {}


def test_throttled_raises_and_task_retries(monkeypatch):
    monkeypatch.setattr(tasks_module, "try_consume", _fake_deny)
    with pytest.raises(tasks_module._ThrottledError) as exc_info:
        asyncio.run(tasks_module._sync_single_product_async(1))
    assert exc_info.value.countdown == 5


def test_supplier_failure_records_failure_and_does_not_apply_sync(monkeypatch, _wire_common):
    from app.integrations.supplier_client import SupplierClientError

    product = _product()
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, error=SupplierClientError("boom"))

    failures = []

    async def fake_record_failure(session, p):
        failures.append(p.id)

    monkeypatch.setattr(tasks_module.product_repo, "record_inventory_sync_failure", fake_record_failure)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert failures == [1]
    assert _wire_common == {}


def test_supplier_failure_at_threshold_fails_over_to_backup(monkeypatch, _wire_common):
    from app.integrations.supplier_client import SupplierClientError

    product = _product(inventory_sync_consecutive_failures=2)  # one more failure hits the threshold of 3
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, error=SupplierClientError("boom"))

    async def fake_record_failure(session, p):
        # Mirrors the real repo function's in-place mutation of the same ORM object.
        p.inventory_sync_consecutive_failures += 1

    monkeypatch.setattr(tasks_module.product_repo, "record_inventory_sync_failure", fake_record_failure)

    failover_calls = []

    async def fake_set_supplier_source(session, p, *, source):
        failover_calls.append(source)

    monkeypatch.setattr(tasks_module.product_repo, "set_supplier_source", fake_set_supplier_source)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert failover_calls == [SupplierSource.BACKUP]


def test_supplier_failure_below_threshold_does_not_fail_over(monkeypatch, _wire_common):
    from app.integrations.supplier_client import SupplierClientError

    product = _product(inventory_sync_consecutive_failures=0)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, error=SupplierClientError("boom"))
    monkeypatch.setattr(tasks_module.product_repo, "record_inventory_sync_failure", lambda session, p: _noop())

    failover_calls = []

    async def fake_set_supplier_source(session, p, *, source):
        failover_calls.append(source)

    monkeypatch.setattr(tasks_module.product_repo, "set_supplier_source", fake_set_supplier_source)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert failover_calls == []


def test_already_on_backup_does_not_attempt_further_failover(monkeypatch, _wire_common):
    from app.integrations.supplier_client import SupplierClientError

    product = _product(supplier_source=SupplierSource.BACKUP, inventory_sync_consecutive_failures=10)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, error=SupplierClientError("boom"))
    monkeypatch.setattr(tasks_module.product_repo, "record_inventory_sync_failure", lambda session, p: _noop())

    failover_calls = []

    async def fake_set_supplier_source(session, p, *, source):
        failover_calls.append(source)

    monkeypatch.setattr(tasks_module.product_repo, "set_supplier_source", fake_set_supplier_source)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert failover_calls == []


def test_price_change_pushed_to_shopify_and_applied(monkeypatch, _wire_common):
    product = _product(listed_price=Decimal("34.99"))
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("12.00"), stock_quantity=40, currency="USD"))
    price_calls, availability_calls = _wire_shopify_publisher(monkeypatch)

    asyncio.run(tasks_module._sync_single_product_async(1))

    # (12 * 3.0) + 4.99 = 40.99
    assert price_calls == [("gid://shopify/Product/123", Decimal("40.99"), Decimal("12.00"))]
    assert availability_calls == []
    assert _wire_common["new_listed_price"] == Decimal("40.99")
    assert _wire_common["stock_quantity"] == 40


def test_stockout_pushed_to_shopify_as_draft_and_applied(monkeypatch, _wire_common):
    product = _product(is_in_stock=True)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("10.00"), stock_quantity=0, currency="USD"))
    price_calls, availability_calls = _wire_shopify_publisher(monkeypatch)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert availability_calls == [("gid://shopify/Product/123", False)]
    assert _wire_common["is_in_stock"] is False


def test_stockout_emits_warning_guardrail_alert(monkeypatch, _wire_common, caplog):
    import logging

    product = _product(is_in_stock=True)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("10.00"), stock_quantity=0, currency="USD"))
    _wire_shopify_publisher(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
        asyncio.run(tasks_module._sync_single_product_async(1))

    alert_records = [r for r in caplog.records if r.name == "guardrails.alerting"]
    assert len(alert_records) == 1
    assert alert_records[0].levelno == logging.WARNING
    assert "stockout_circuit_breaker" in alert_records[0].message


def test_restock_does_not_emit_guardrail_alert(monkeypatch, _wire_common, caplog):
    import logging

    product = _product(is_in_stock=False)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("10.00"), stock_quantity=40, currency="USD"))
    _wire_shopify_publisher(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
        asyncio.run(tasks_module._sync_single_product_async(1))

    alert_records = [r for r in caplog.records if r.name == "guardrails.alerting"]
    assert alert_records == []


def test_implausible_cost_jump_skips_cycle_and_alerts(monkeypatch, _wire_common, caplog):
    """
    CLAUDE.md production bar: "every ... financial formula has an
    explicit, testable ceiling." Day 11's price push is fully automated
    with no human review -- a corrupted supplier response reporting a
    wild cost jump must not be applied to the live storefront price.
    """
    import logging

    product = _product(raw_cost=Decimal("10.00"), listed_price=Decimal("34.99"))
    _wire_product(monkeypatch, product)
    # 10.00 -> 500.00 is a 50x jump, far past the 5x default ceiling.
    _wire_supplier_snapshot(
        monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("500.00"), stock_quantity=40, currency="USD")
    )
    price_calls, availability_calls = _wire_shopify_publisher(monkeypatch)

    with caplog.at_level(logging.CRITICAL, logger="guardrails.alerting"):
        asyncio.run(tasks_module._sync_single_product_async(1))

    assert price_calls == []
    assert availability_calls == []
    assert _wire_common == {}  # apply_inventory_sync never called -- nothing on the row touched

    alert_records = [r for r in caplog.records if r.name == "guardrails.alerting"]
    assert len(alert_records) == 1
    assert "supplier_cost_change_implausible" in alert_records[0].message


def test_ceiling_multiple_is_actually_read_from_settings_not_the_guardrail_default(monkeypatch, _wire_common):
    """
    Distinct from the test above: `_FakeSettings.supplier_cost_change_max_multiple`
    there happens to equal `is_supplier_cost_change_plausible`'s own
    hardcoded default (5), so that test alone couldn't catch a bug where
    the task silently ignored `settings` and fell back to the
    guardrail's default anyway. Uses a deliberately tighter configured
    multiple (2x) to prove the value is actually threaded through.
    """

    class _TighterCeilingSettings(_FakeSettings):
        supplier_cost_change_max_multiple = 2.0

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _TighterCeilingSettings())

    product = _product(raw_cost=Decimal("10.00"), listed_price=Decimal("34.99"))
    _wire_product(monkeypatch, product)
    # 10.00 -> 25.00 is a 2.5x jump: plausible against the guardrail's
    # own 5x default, implausible against this test's configured 2x.
    _wire_supplier_snapshot(
        monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("25.00"), stock_quantity=40, currency="USD")
    )
    price_calls, _ = _wire_shopify_publisher(monkeypatch)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert price_calls == []
    assert _wire_common == {}


def test_plausible_cost_change_proceeds_normally(monkeypatch, _wire_common, caplog):
    import logging

    product = _product(raw_cost=Decimal("10.00"), listed_price=Decimal("34.99"))
    _wire_product(monkeypatch, product)
    # 10.00 -> 12.00 is well within the 5x ceiling -- a real, legitimate cost change.
    _wire_supplier_snapshot(
        monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("12.00"), stock_quantity=40, currency="USD")
    )
    price_calls, _ = _wire_shopify_publisher(monkeypatch)

    with caplog.at_level(logging.CRITICAL, logger="guardrails.alerting"):
        asyncio.run(tasks_module._sync_single_product_async(1))

    assert price_calls == [("gid://shopify/Product/123", Decimal("40.99"), Decimal("12.00"))]
    alert_records = [r for r in caplog.records if r.name == "guardrails.alerting"]
    assert not [r for r in alert_records if "supplier_cost_change_implausible" in r.message]


def test_no_change_does_not_call_shopify(monkeypatch, _wire_common):
    product = _product(listed_price=Decimal("34.99"), is_in_stock=True)
    _wire_product(monkeypatch, product)
    # (10 * 3.0) + 4.99 = 34.99 -- unchanged cost, unchanged price, in stock.
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("10.00"), stock_quantity=40, currency="USD"))
    price_calls, availability_calls = _wire_shopify_publisher(monkeypatch)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert price_calls == []
    assert availability_calls == []
    assert _wire_common["new_raw_cost"] == Decimal("10.00")


def test_shopify_push_failure_records_failure_and_does_not_apply_sync(monkeypatch, _wire_common):
    from app.integrations.shopify_admin import ShopifyAdminError

    product = _product(listed_price=Decimal("34.99"))
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("12.00"), stock_quantity=40, currency="USD"))
    _wire_shopify_publisher(monkeypatch, error=ShopifyAdminError("shopify down"))

    failures = []

    async def fake_record_failure(session, p):
        failures.append(p.id)

    monkeypatch.setattr(tasks_module.product_repo, "record_inventory_sync_failure", fake_record_failure)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert failures == [1]
    assert _wire_common == {}


def test_unpriced_product_skips_shopify_price_push(monkeypatch, _wire_common):
    product = _product(listed_price=None)
    _wire_product(monkeypatch, product)
    _wire_supplier_snapshot(monkeypatch, snapshot=SupplierSnapshot(cost=Decimal("12.00"), stock_quantity=40, currency="USD"))
    price_calls, availability_calls = _wire_shopify_publisher(monkeypatch)

    asyncio.run(tasks_module._sync_single_product_async(1))

    assert price_calls == []
    assert _wire_common["new_listed_price"] is None


async def _noop():
    return None
