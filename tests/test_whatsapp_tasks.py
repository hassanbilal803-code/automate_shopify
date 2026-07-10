"""
Tests the WhatsApp Celery task orchestration by monkeypatching the
repository layer and WhatsAppClient -- the same "fake the I/O boundary"
approach used for the product pipeline task tests.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.integrations.whatsapp_client import WhatsAppClientError
from app.models.order import OrderStatus
from app.tasks import whatsapp_tasks as tasks_module


class _FakeOrder:
    def __init__(self, **overrides):
        self.id = 1
        self.shopify_order_id = "900123"
        self.customer_phone = "+923001234567"
        self.subtotal = Decimal("1500")
        self.currency = "PKR"
        self.whatsapp_opt_in = True
        self.status = OrderStatus.PENDING_CONFIRMATION
        # Defaults to "just now" -- well within the 24h session window,
        # matching the normal case (this ack is sent right after the
        # inbound message that triggered it). Tests exercising the
        # outside-the-window path override this explicitly.
        self.last_customer_message_at = datetime.now(timezone.utc)
        self.__dict__.update(overrides)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    whatsapp_confirm_template_name = "order_confirmation_cod"
    whatsapp_transcript_retention_days = 30


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def _wire_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())

    class _FakeEngineWithDispose:
        async def dispose(self):
            pass

    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngineWithDispose())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    logged = []

    async def fake_log_message(session, **kwargs):
        logged.append(kwargs)

    monkeypatch.setattr(tasks_module.whatsapp_repo, "log_message", fake_log_message)

    import app.services.alerting as alerting_module

    async def fake_create_alert(session, **kwargs):
        pass

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return logged


def test_confirmation_template_skipped_without_opt_in(monkeypatch, _wire_common):
    order = _FakeOrder(whatsapp_opt_in=False)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("should not construct WhatsAppClient without opt-in")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _boom)

    import asyncio

    asyncio.run(tasks_module._send_order_confirmation_template_async(1))
    assert _wire_common == []


def test_confirmation_template_skipped_if_not_pending(monkeypatch, _wire_common):
    order = _FakeOrder(status=OrderStatus.HIGH_RISK_HOLD)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("should not construct WhatsAppClient for a non-pending order")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _boom)

    import asyncio

    asyncio.run(tasks_module._send_order_confirmation_template_async(1))
    assert _wire_common == []


def test_confirmation_template_sent_and_logged(monkeypatch, _wire_common):
    order = _FakeOrder()

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    class _FakeClient:
        def __init__(self, settings):
            pass

        async def send_confirmation_template(self, **kwargs):
            return "wamid.123"

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeClient)

    import asyncio

    asyncio.run(tasks_module._send_order_confirmation_template_async(1))
    assert len(_wire_common) == 1
    assert _wire_common[0]["template_name"] == "order_confirmation_cod"


def test_confirmation_template_client_error_propagates_for_retry(monkeypatch, _wire_common):
    order = _FakeOrder()

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    class _FailingClient:
        def __init__(self, settings):
            pass

        async def send_confirmation_template(self, **kwargs):
            raise WhatsAppClientError("not configured")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FailingClient)

    import asyncio

    with pytest.raises(WhatsAppClientError):
        asyncio.run(tasks_module._send_order_confirmation_template_async(1))


def test_send_order_state_ack_confirm(monkeypatch, _wire_common):
    order = _FakeOrder()

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    sent = {}

    class _FakeClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            sent["phone"] = phone
            sent["body"] = body
            return "wamid.ack"

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeClient)

    import asyncio

    asyncio.run(tasks_module._send_order_state_ack_async(1, "confirm_order"))
    assert "900123" in sent["body"]
    assert len(_wire_common) == 1


def test_send_order_state_ack_outside_session_window_skips_send_and_alerts(monkeypatch, _wire_common, caplog):
    """
    Day 13 [CRITICAL]: Meta rejects free-form replies more than 24h
    after the customer's last inbound message -- with no approved
    fallback template for this ack, the correct behavior is to skip the
    doomed send and alert, not retry it forever.
    """
    import logging

    order = _FakeOrder(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=25))

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("must not attempt a free-text send outside the session window")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _boom)

    import asyncio

    with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
        asyncio.run(tasks_module._send_order_state_ack_async(1, "confirm_order"))

    assert _wire_common == []  # no message logged -- nothing was actually sent
    alert_records = [r for r in caplog.records if r.name == "guardrails.alerting"]
    assert len(alert_records) == 1
    assert "whatsapp_ack_outside_session_window" in alert_records[0].message


def test_send_order_state_ack_with_no_prior_inbound_message_is_treated_as_outside_window(
    monkeypatch, _wire_common
):
    """`last_customer_message_at=None` must not crash and must not be treated as 'always allowed'."""
    order = _FakeOrder(last_customer_message_at=None)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("must not attempt a free-text send with no prior inbound message")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _boom)

    import asyncio

    asyncio.run(tasks_module._send_order_state_ack_async(1, "confirm_order"))
    assert _wire_common == []


def test_resolve_human_reviewed_order_confirm_sends_ack_and_books_waybill(monkeypatch, _wire_common):
    order = _FakeOrder(status=OrderStatus.PENDING_CONFIRMATION)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    marked = {}

    async def fake_mark_confirmed(session, o):
        marked["status"] = "confirmed"

    async def fake_mark_cancelled(session, o):
        marked["status"] = "cancelled"

    monkeypatch.setattr(tasks_module.order_repo, "mark_confirmed", fake_mark_confirmed)
    monkeypatch.setattr(tasks_module.order_repo, "mark_cancelled", fake_mark_cancelled)

    ack_calls = []
    monkeypatch.setattr(
        tasks_module.send_order_state_ack, "delay", lambda order_id, action: ack_calls.append((order_id, action))
    )

    import app.tasks.courier_tasks as courier_tasks_module
    import app.tasks.supplier_order_tasks as supplier_order_tasks_module

    waybill_calls = []
    monkeypatch.setattr(
        courier_tasks_module.generate_waybill_for_order, "delay", lambda order_id: waybill_calls.append(order_id)
    )
    supplier_calls = []
    monkeypatch.setattr(
        supplier_order_tasks_module.place_supplier_orders_for_order,
        "delay",
        lambda order_id: supplier_calls.append(order_id),
    )

    import asyncio

    result = asyncio.run(tasks_module.resolve_human_reviewed_order_async(1, action="confirm_order"))

    assert marked["status"] == "confirmed"
    assert ack_calls == [(1, "confirm_order")]
    assert waybill_calls == [1]
    assert supplier_calls == [1]
    assert "resolved as confirm_order" in result


def test_resolve_human_reviewed_order_cancel_sends_ack_and_skips_waybill(monkeypatch, _wire_common):
    order = _FakeOrder(status=OrderStatus.PENDING_CONFIRMATION)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    marked = {}

    async def fake_mark_cancelled(session, o):
        marked["status"] = "cancelled"

    monkeypatch.setattr(tasks_module.order_repo, "mark_cancelled", fake_mark_cancelled)

    ack_calls = []
    monkeypatch.setattr(
        tasks_module.send_order_state_ack, "delay", lambda order_id, action: ack_calls.append((order_id, action))
    )

    import app.tasks.courier_tasks as courier_tasks_module

    def _boom(*a, **kw):
        raise AssertionError("must not book a waybill on cancel")

    monkeypatch.setattr(courier_tasks_module.generate_waybill_for_order, "delay", _boom)

    import asyncio

    result = asyncio.run(tasks_module.resolve_human_reviewed_order_async(1, action="cancel_order"))

    assert marked["status"] == "cancelled"
    assert ack_calls == [(1, "cancel_order")]
    assert "resolved as cancel_order" in result


def test_resolve_human_reviewed_order_not_found_returns_message_without_side_effects(monkeypatch, _wire_common):
    async def fake_get_by_id(session, order_id):
        return None

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("must not enqueue anything for a missing order")

    monkeypatch.setattr(tasks_module.send_order_state_ack, "delay", _boom)

    import asyncio

    result = asyncio.run(tasks_module.resolve_human_reviewed_order_async(999, action="confirm_order"))
    assert "not found" in result


def test_resolve_human_reviewed_order_already_resolved_is_a_no_op(monkeypatch, _wire_common):
    order = _FakeOrder(status=OrderStatus.CONFIRMED)

    async def fake_get_by_id(session, order_id):
        return order

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_by_id)

    def _boom(*a, **kw):
        raise AssertionError("must not re-resolve an order that's no longer pending_confirmation")

    monkeypatch.setattr(tasks_module.send_order_state_ack, "delay", _boom)

    import asyncio

    result = asyncio.run(tasks_module.resolve_human_reviewed_order_async(1, action="confirm_order"))
    assert "not pending_confirmation" in result


def test_resolve_human_reviewed_order_rejects_unsupported_action(_wire_common):
    import asyncio

    with pytest.raises(ValueError):
        asyncio.run(tasks_module.resolve_human_reviewed_order_async(1, action="route_to_human"))


def test_purge_expired_transcripts_returns_count(monkeypatch, _wire_common):
    async def fake_purge(session, *, retention_days):
        assert retention_days == 30
        return 7

    monkeypatch.setattr(tasks_module.whatsapp_repo, "purge_expired_messages", fake_purge)

    import asyncio

    deleted = asyncio.run(tasks_module._purge_expired_whatsapp_transcripts_async())
    assert deleted == 7
