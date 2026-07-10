"""
Tests the Day 22 courier waybill task orchestration by monkeypatching
the repository layer, the courier client, and the alerting module --
same "fake the I/O boundary" approach used for the other Celery task tests.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.integrations.courier_client import CourierClientError, CourierWaybillResult
from app.models.order import Order, OrderStatus
from app.schemas.enrichment import MarketLocale
from app.services.fraud import RiskTag
from app.tasks import courier_tasks as tasks_module


def _order(**overrides) -> Order:
    defaults = dict(
        id=1,
        shopify_order_id="900123",
        market=MarketLocale.PAKISTAN_DOMESTIC,
        status=OrderStatus.CONFIRMED,
        risk_tag=RiskTag.CLEAR,
        customer_phone="03001234567",
        address_line="House 1 Street 2 Lahore",
        subtotal=Decimal("1500"),
        currency="PKR",
        waybill_number=None,
    )
    defaults.update(overrides)
    return Order(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    trax_api_base_url = "https://trax.example.com"
    trax_api_key = "trax-key"
    postex_api_base_url = None
    postex_api_key = None
    courier_fee_max_plausible_pkr = 1000.00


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

    applied = {}

    async def fake_apply_courier_waybill(session, order, **kwargs):
        applied.update(kwargs)

    monkeypatch.setattr(tasks_module.order_repo, "apply_courier_waybill", fake_apply_courier_waybill)

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return {"applied": applied, "alerts": alerts}


def _wire_order(monkeypatch, order):
    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)


def _wire_courier_client(monkeypatch, *, result=None, error=None):
    class _FakeClient:
        async def book_waybill(self, request):
            if error is not None:
                raise error
            return result

    monkeypatch.setattr(tasks_module, "_build_courier_client", lambda settings: _FakeClient())


def test_order_not_found_is_a_noop(monkeypatch, _wire_common):
    async def fake_get_by_id(session, order_id):
        return None

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)
    asyncio.run(tasks_module._generate_waybill_async(999))
    assert _wire_common["applied"] == {}


def test_non_confirmed_order_is_skipped(monkeypatch, _wire_common):
    order = _order(status=OrderStatus.PENDING_CONFIRMATION)
    _wire_order(monkeypatch, order)

    asyncio.run(tasks_module._generate_waybill_async(1))

    assert _wire_common["applied"] == {}


def test_already_has_waybill_is_skipped(monkeypatch, _wire_common):
    order = _order(waybill_number="TRX-EXISTING")
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch, result=CourierWaybillResult(waybill_number="TRX-NEW", courier_name="trax", quoted_fee=None)
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    assert _wire_common["applied"] == {}


def test_successful_booking_applies_waybill(monkeypatch, _wire_common):
    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch,
        result=CourierWaybillResult(waybill_number="TRX-9988", courier_name="trax", quoted_fee=Decimal("220.00")),
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    applied = _wire_common["applied"]
    assert applied["waybill_number"] == "TRX-9988"
    assert applied["courier_name"] == "trax"
    assert applied["quoted_fee"] == Decimal("220.00")
    assert isinstance(applied["generated_at"], datetime)
    assert applied["generated_at"].tzinfo is not None


def test_implausible_quoted_fee_is_clipped_and_alerts(monkeypatch, _wire_common):
    """
    CLAUDE.md production bar: "every ... financial formula has an
    explicit, testable ceiling." A corrupted/anomalous courier-quoted fee
    must not be applied as-is -- the waybill is still recorded (it's
    real), but the fee figure is clipped and a CRITICAL alert fired.
    """
    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch,
        result=CourierWaybillResult(waybill_number="TRX-9988", courier_name="trax", quoted_fee=Decimal("75000")),
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    applied = _wire_common["applied"]
    assert applied["waybill_number"] == "TRX-9988"
    assert applied["quoted_fee"] == Decimal("1000")  # clipped to the ceiling, not the raw 75000

    alerts = _wire_common["alerts"]
    matching = [a for a in alerts if a["name"] == "courier_fee_implausible"]
    assert len(matching) == 1
    assert matching[0]["context"]["reported_quoted_fee"] == "75000"


def test_ceiling_is_actually_read_from_settings_not_the_guardrail_default(monkeypatch, _wire_common):
    """
    Distinct from the test above: `_FakeSettings.courier_fee_max_plausible_pkr`
    there happens to equal `is_courier_fee_plausible`'s own hardcoded
    default (1000), so that test alone couldn't catch a bug where the
    task silently ignored `settings` and fell back to the guardrail's
    default anyway. This uses a deliberately different configured
    ceiling (300) to prove the value is actually threaded through.
    """

    class _CustomCeilingSettings(_FakeSettings):
        courier_fee_max_plausible_pkr = 300.00

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _CustomCeilingSettings())

    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch,
        result=CourierWaybillResult(waybill_number="TRX-9988", courier_name="trax", quoted_fee=Decimal("500")),
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    # 500 is implausible against a 300 ceiling (though plausible against
    # the guardrail's own 1000 default) -- clipped to 300, not 1000, only
    # if the configured value was actually used.
    assert _wire_common["applied"]["quoted_fee"] == Decimal("300.0")


def test_plausible_quoted_fee_passes_through_without_alert(monkeypatch, _wire_common):
    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch,
        result=CourierWaybillResult(waybill_number="TRX-9988", courier_name="trax", quoted_fee=Decimal("220.00")),
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    assert _wire_common["applied"]["quoted_fee"] == Decimal("220.00")
    assert not [a for a in _wire_common["alerts"] if a["name"] == "courier_fee_implausible"]


def test_none_quoted_fee_is_untouched(monkeypatch, _wire_common):
    """A courier response that just doesn't return a fee must not be treated as implausible."""
    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(
        monkeypatch,
        result=CourierWaybillResult(waybill_number="TRX-9988", courier_name="trax", quoted_fee=None),
    )

    asyncio.run(tasks_module._generate_waybill_async(1))

    assert _wire_common["applied"]["quoted_fee"] is None
    assert not [a for a in _wire_common["alerts"] if a["name"] == "courier_fee_implausible"]


def test_courier_failure_emits_critical_alert_and_does_not_apply(monkeypatch, _wire_common):
    order = _order()
    _wire_order(monkeypatch, order)
    _wire_courier_client(monkeypatch, error=CourierClientError("no courier configured"))

    asyncio.run(tasks_module._generate_waybill_async(1))

    assert _wire_common["applied"] == {}
    alerts = _wire_common["alerts"]
    assert len(alerts) == 1
    assert alerts[0]["name"] == "courier_waybill_failed"
    from app.models.guardrail_alert import AlertSeverity

    assert alerts[0]["severity"] == AlertSeverity.CRITICAL
    assert alerts[0]["context"]["order_id"] == 1


def test_build_courier_client_prefers_trax_when_both_configured():
    class _Settings:
        trax_api_base_url = "https://trax.example.com"
        trax_api_key = "trax-key"
        postex_api_base_url = "https://postex.example.com"
        postex_api_key = "postex-key"

    client = tasks_module._build_courier_client(_Settings())
    assert client._name == "trax"


def test_build_courier_client_falls_back_to_postex():
    class _Settings:
        trax_api_base_url = None
        trax_api_key = None
        postex_api_base_url = "https://postex.example.com"
        postex_api_key = "postex-key"

    client = tasks_module._build_courier_client(_Settings())
    assert client._name == "postex"


def test_build_courier_client_raises_when_neither_configured():
    class _Settings:
        trax_api_base_url = None
        trax_api_key = None
        postex_api_base_url = None
        postex_api_key = None

    with pytest.raises(CourierClientError, match="no courier configured"):
        tasks_module._build_courier_client(_Settings())
