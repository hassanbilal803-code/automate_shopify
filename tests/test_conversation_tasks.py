"""
Tests the Module 7 extension (AI conversation responder) task
orchestration by monkeypatching the repository layer, the Claude
conversation client, the WhatsApp client, and the alerting module --
same "fake the I/O boundary" approach as test_supplier_order_tasks.py.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.ai.conversation_client import ClaudeConversationDraft, ConversationError, ConversationRefused
from app.ai.spend_tracker import ClaudeSpendCapExceeded
from app.integrations.whatsapp_client import WhatsAppClientError
from app.models.order import Order, OrderStatus
from app.models.order_line_item import OrderLineItem
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.services.fraud import RiskTag
from app.tasks import conversation_tasks as tasks_module


def _order(**overrides) -> Order:
    defaults = dict(
        id=1,
        shopify_order_id="900123",
        market=MarketLocale.PAKISTAN_DOMESTIC,
        status=OrderStatus.PENDING_CONFIRMATION,
        risk_tag=RiskTag.CLEAR,
        customer_phone="03001234567",
        address_line="House 1 Street 2",
        subtotal=Decimal("1500"),
        currency="PKR",
        last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    defaults.update(overrides)
    return Order(**defaults)


def _message_log(**overrides):
    class _FakeMessageLog:
        def __init__(self, **kw):
            self.id = kw.get("id", 10)
            self.routed_to_human = kw.get("routed_to_human", True)
            self.answered_by_ai = kw.get("answered_by_ai", False)

    return _FakeMessageLog(**overrides)


def _line_item(**overrides) -> OrderLineItem:
    defaults = dict(
        id=5,
        order_id=1,
        source_product_id="gid://shopify/Product/999",
        vendor="cjdropshipping",
        quantity=1,
        unit_price=Decimal("10.00"),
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
        title="Widget",
        bullet_points=["Durable"],
        faqs=[{"question": "Is this waterproof?", "answer": "Yes, IPX4 rated."}],
    )
    defaults.update(overrides)
    return Product(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    anthropic_api_key = "test-key"
    claude_model = "claude-opus-4-8"
    claude_daily_spend_cap_usd = 25.0
    claude_input_price_per_mtok_usd = 3.0
    claude_output_price_per_mtok_usd = 15.0
    whatsapp_ai_conversation_enabled = True
    whatsapp_phone_number_id = "123"
    whatsapp_access_token = "test-token"
    whatsapp_api_version = "v19.0"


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
    monkeypatch.setattr(tasks_module.order_line_item_repo, "get_line_items_for_order", _default_line_items)

    logged = []
    marked_answered = []

    async def fake_log_message(session, **kwargs):
        logged.append(kwargs)

    async def fake_mark_ai_answered(session, message_log):
        marked_answered.append(message_log.id)

    monkeypatch.setattr(tasks_module.whatsapp_repo, "log_message", fake_log_message)
    monkeypatch.setattr(tasks_module.whatsapp_repo, "mark_ai_answered", fake_mark_ai_answered)

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    return {"logged": logged, "marked_answered": marked_answered, "alerts": alerts}


async def _default_line_items(session, order_id):
    return [_line_item()]


def _wire_order_and_log(monkeypatch, order, message_log):
    async def fake_get_order_by_id(session, order_id):
        return order

    async def fake_get_log_by_id(session, message_log_id):
        return message_log

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_order_by_id)
    monkeypatch.setattr(tasks_module.whatsapp_repo, "get_by_id", fake_get_log_by_id)


def _wire_product_lookup(monkeypatch, products_by_shopify_id: dict):
    async def fake_get_by_shopify_product_id(session, shopify_product_id):
        return products_by_shopify_id.get(shopify_product_id)

    monkeypatch.setattr(tasks_module.product_repo, "get_by_shopify_product_id", fake_get_by_shopify_product_id)


def test_disabled_feature_flag_is_a_noop(monkeypatch, _wire_common):
    class _DisabledSettings(_FakeSettings):
        whatsapp_ai_conversation_enabled = False

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _DisabledSettings())

    def _boom(**kwargs):
        raise AssertionError("should not construct anything once the feature flag is off")

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", _boom)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))

    assert _wire_common["logged"] == []
    assert _wire_common["marked_answered"] == []


def test_order_or_message_log_not_found_is_a_noop(monkeypatch, _wire_common):
    async def fake_get_order_by_id(session, order_id):
        return None

    async def fake_get_log_by_id(session, message_log_id):
        return _message_log()

    monkeypatch.setattr(tasks_module.order_repo, "get_by_id", fake_get_order_by_id)
    monkeypatch.setattr(tasks_module.whatsapp_repo, "get_by_id", fake_get_log_by_id)

    asyncio.run(tasks_module._generate_conversation_reply_async(999, 10, "hello"))

    assert _wire_common["logged"] == []


def test_outside_session_window_skips_claude_entirely(monkeypatch, _wire_common):
    order = _order(last_customer_message_at=datetime.now(timezone.utc) - timedelta(hours=48))
    _wire_order_and_log(monkeypatch, order, _message_log())

    def _boom(**kwargs):
        raise AssertionError("should not call Claude outside the 24h session window")

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", _boom)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))

    assert _wire_common["marked_answered"] == []


def test_conversation_error_is_a_noop_not_raised(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        raise ConversationError("Claude rate limited")

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))

    assert _wire_common["marked_answered"] == []


def test_refusal_is_a_noop(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        raise ConversationRefused("cyber")

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))

    assert _wire_common["marked_answered"] == []


def test_spend_cap_exceeded_is_a_noop(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        raise ClaudeSpendCapExceeded(Decimal("25"), Decimal("25"))

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))

    assert _wire_common["marked_answered"] == []


def test_low_confidence_leaves_routed_to_human(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        return ClaudeConversationDraft(reply="Not sure", can_answer_confidently=False)

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "can I get a refund?"))

    assert _wire_common["marked_answered"] == []
    assert _wire_common["logged"] == []


def test_compliance_filter_violation_blocks_send_and_alerts(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        return ClaudeConversationDraft(reply="Sure, I'll issue a full refund.", can_answer_confidently=True)

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    class _FakeWhatsAppClient:
        def __init__(self, settings):
            raise AssertionError("should not construct a WhatsApp client for a blocked reply")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeWhatsAppClient)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "can I get a refund?"))

    assert _wire_common["marked_answered"] == []
    assert any(a["name"] == "whatsapp_ai_reply_blocked_by_filter" for a in _wire_common["alerts"])


def test_successful_reply_sends_logs_and_marks_answered(monkeypatch, _wire_common):
    order = _order()
    message_log = _message_log()
    _wire_order_and_log(monkeypatch, order, message_log)
    _wire_product_lookup(monkeypatch, {"gid://shopify/Product/999": _product()})

    captured_prompt_kwargs = {}

    async def fake_generate(**kwargs):
        captured_prompt_kwargs.update(kwargs)
        return ClaudeConversationDraft(reply="Yes, it's IPX4 rated.", can_answer_confidently=True)

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    sent_messages = []

    class _FakeWhatsAppClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            sent_messages.append((phone, body))

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FakeWhatsAppClient)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "Is this waterproof?"))

    assert _wire_common["marked_answered"] == [message_log.id]
    assert len(sent_messages) == 1
    assert sent_messages[0] == (order.customer_phone, "Yes, it's IPX4 rated.")
    assert _wire_common["logged"][0]["body"] == "Yes, it's IPX4 rated."
    assert captured_prompt_kwargs["product_titles"] == ["Widget"]
    assert captured_prompt_kwargs["faqs"] == [{"question": "Is this waterproof?", "answer": "Yes, IPX4 rated."}]


def test_unresolved_line_item_product_is_excluded_from_context(monkeypatch, _wire_common):
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})  # no product resolves

    captured_prompt_kwargs = {}

    async def fake_generate(**kwargs):
        captured_prompt_kwargs.update(kwargs)
        return ClaudeConversationDraft(reply="I'm not sure.", can_answer_confidently=False)

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "Is this waterproof?"))

    assert captured_prompt_kwargs["product_titles"] == []
    assert captured_prompt_kwargs["faqs"] == []


def test_whatsapp_client_error_propagates_for_celery_retry(monkeypatch, _wire_common):
    """
    Proves the async function lets a WhatsAppClientError (send failure,
    or WHATSAPP_ACCESS_TOKEN not configured -- BLOCKED-ON-HUMAN #9)
    propagate uncaught -- the `@celery_app.task(bind=True, ...)` wrapper's
    `except WhatsAppClientError: raise self.retry(...)` is what actually
    catches it, matching every other WhatsApp-sending task's convention.
    """
    order = _order()
    _wire_order_and_log(monkeypatch, order, _message_log())
    _wire_product_lookup(monkeypatch, {})

    async def fake_generate(**kwargs):
        return ClaudeConversationDraft(reply="Yes, it ships in 3-5 days.", can_answer_confidently=True)

    monkeypatch.setattr(tasks_module, "generate_conversation_reply", fake_generate)

    class _FailingWhatsAppClient:
        def __init__(self, settings):
            pass

        async def send_text(self, *, phone, body):
            raise WhatsAppClientError("not configured")

    monkeypatch.setattr(tasks_module, "WhatsAppClient", _FailingWhatsAppClient)

    with pytest.raises(WhatsAppClientError):
        asyncio.run(tasks_module._generate_conversation_reply_async(1, 10, "when will it arrive?"))
