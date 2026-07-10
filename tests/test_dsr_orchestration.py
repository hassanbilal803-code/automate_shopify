"""Tests app.services.dsr_orchestration by faking the repository layer."""
from __future__ import annotations

import pytest

from app.models.order import OrderStatus
from app.services import dsr_orchestration


class _FakeOrder:
    def __init__(self, id, shopify_order_id, status, market=None, subtotal="1500", currency="PKR"):
        from app.schemas.enrichment import MarketLocale

        self.id = id
        self.shopify_order_id = shopify_order_id
        self.status = status
        self.customer_phone = "03001234567"
        self.address_line = "Real Address"
        self.subtotal = subtotal
        self.currency = currency
        self.market = market if market is not None else MarketLocale.PAKISTAN_DOMESTIC
        from datetime import datetime, timezone

        self.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _FakeMessage:
    def __init__(self, id, order_id=None, body="hi"):
        self.id = id
        self.order_id = order_id
        self.body = body
        from app.models.whatsapp_message import MessageDirection
        from datetime import datetime, timezone

        self.direction = MessageDirection.INBOUND
        self.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_fulfill_erasure_request_erases_terminal_orders_and_deletes_messages(monkeypatch):
    orders = [
        _FakeOrder(1, "900001", OrderStatus.FULFILLED),
        _FakeOrder(2, "900002", OrderStatus.RTO),
    ]
    erased_ids = []

    async def fake_find_orders(session, *, normalized_phone):
        return orders

    async def fake_erase(session, order):
        erased_ids.append(order.id)

    async def fake_delete_messages(session, *, normalized_phone):
        return 5

    monkeypatch.setattr(dsr_orchestration.order_repo, "find_by_normalized_phone", fake_find_orders)
    monkeypatch.setattr(dsr_orchestration.order_repo, "erase_order_pii_now", fake_erase)
    monkeypatch.setattr(dsr_orchestration.whatsapp_repo, "delete_by_normalized_phone", fake_delete_messages)

    result = await dsr_orchestration.fulfill_erasure_request(session=object(), phone="0300-1234567")

    assert erased_ids == [1, 2]
    assert result.whatsapp_messages_deleted == 5
    assert result.any_orders_refused is False
    assert len(result.order_outcomes) == 2


@pytest.mark.asyncio
async def test_fulfill_erasure_request_refuses_active_orders(monkeypatch):
    orders = [
        _FakeOrder(1, "900001", OrderStatus.CONFIRMED),
        _FakeOrder(2, "900002", OrderStatus.FULFILLED),
    ]
    erased_ids = []

    async def fake_find_orders(session, *, normalized_phone):
        return orders

    async def fake_erase(session, order):
        erased_ids.append(order.id)

    async def fake_delete_messages(session, *, normalized_phone):
        return 0

    monkeypatch.setattr(dsr_orchestration.order_repo, "find_by_normalized_phone", fake_find_orders)
    monkeypatch.setattr(dsr_orchestration.order_repo, "erase_order_pii_now", fake_erase)
    monkeypatch.setattr(dsr_orchestration.whatsapp_repo, "delete_by_normalized_phone", fake_delete_messages)

    result = await dsr_orchestration.fulfill_erasure_request(session=object(), phone="0300-1234567")

    # Only the FULFILLED order (id=2) is actually erased.
    assert erased_ids == [2]
    assert result.any_orders_refused is True
    refused = [o for o in result.order_outcomes if not o.erased]
    assert len(refused) == 1
    assert refused[0].order_id == 1
    assert "confirmed" in refused[0].reason


@pytest.mark.asyncio
async def test_fulfill_export_request_returns_serializable_dict(monkeypatch):
    orders = [_FakeOrder(1, "900001", OrderStatus.FULFILLED)]
    messages = [_FakeMessage(1, order_id=1, body="hello")]

    async def fake_find_orders(session, *, normalized_phone):
        return orders

    async def fake_find_messages(session, *, normalized_phone):
        return messages

    monkeypatch.setattr(dsr_orchestration.order_repo, "find_by_normalized_phone", fake_find_orders)
    monkeypatch.setattr(dsr_orchestration.whatsapp_repo, "find_by_normalized_phone", fake_find_messages)

    result = await dsr_orchestration.fulfill_export_request(session=object(), phone="0300-1234567")

    assert result["orders"][0]["shopify_order_id"] == "900001"
    assert result["whatsapp_messages"][0]["body"] == "hello"
    assert result["normalized_phone"].startswith("+92")

    import json

    json.dumps(result)  # must be JSON-serializable end to end
