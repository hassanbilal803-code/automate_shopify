from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.models.order import OrderStatus

APP_SECRET = "test-meta-secret"
VERIFY_TOKEN = "test-verify-token"


def _sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _text_message_payload(phone: str, text: str, *, message_id: str = "wamid.default-text-1") -> bytes:
    return json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {"from": phone, "id": message_id, "type": "text", "text": {"body": text}}
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()


def _button_reply_payload(phone: str, button_id: str, *, message_id: str = "wamid.default-button-1") -> bytes:
    return json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": phone,
                                        "id": message_id,
                                        "type": "interactive",
                                        "interactive": {
                                            "type": "button_reply",
                                            "button_reply": {"id": button_id, "title": "x"},
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", VERIFY_TOKEN)
    from app.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def _fake_redis_claim(monkeypatch):
    """
    Fakes the per-message idempotency claim so these tests exercise HMAC +
    routing logic without a live Redis -- identical rationale and shape to
    test_webhooks_shopify.py's fixture of the same name.
    """
    import app.webhooks.whatsapp as whatsapp_module

    seen: set[str] = set()

    async def fake_claim(redis_client, message_id, *, namespace):
        key = f"{namespace}:{message_id}"
        if key in seen:
            return False
        seen.add(key)
        return True

    async def fake_release(redis_client, message_id, *, namespace):
        seen.discard(f"{namespace}:{message_id}")

    monkeypatch.setattr(whatsapp_module, "claim_webhook_delivery", fake_claim)
    monkeypatch.setattr(whatsapp_module, "release_webhook_delivery", fake_release)
    monkeypatch.setattr(whatsapp_module, "get_redis", lambda: object())

    return {"seen": seen}


class _FakeAsyncSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        pass


class _FakeOrder:
    def __init__(self, id=1, status=OrderStatus.PENDING_CONFIRMATION):
        self.id = id
        self.status = status
        self.shopify_order_id = "900123"
        self.customer_phone = "+923001234567"


class _FakeMessageLog:
    def __init__(self, id):
        self.id = id


@pytest.fixture
def _wire_fakes(monkeypatch):
    """
    Sets env vars before importing app.tasks.whatsapp_tasks (which imports
    app.core.celery_app, which reads Settings at module import time) --
    same reasoning as test_webhooks_shopify.py's _fake_pipeline_wiring.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")

    import app.tasks.conversation_tasks as conversation_tasks_module
    import app.tasks.courier_tasks as courier_tasks_module
    import app.tasks.supplier_order_tasks as supplier_order_tasks_module
    import app.tasks.whatsapp_tasks as whatsapp_tasks_module
    import app.webhooks.whatsapp as whatsapp_module

    monkeypatch.setattr(whatsapp_module, "get_sessionmaker", lambda: (lambda: _FakeAsyncSession()))
    monkeypatch.setattr(whatsapp_tasks_module.send_order_state_ack, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(courier_tasks_module.generate_waybill_for_order, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(supplier_order_tasks_module.place_supplier_orders_for_order, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(
        conversation_tasks_module.generate_conversation_reply_task, "delay", lambda *a, **kw: None
    )

    calls = {"mark_confirmed": False, "mark_cancelled": False, "logged": [], "last_message_at_updated": False}

    async def fake_update_last_message(session, order, *, at):
        calls["last_message_at_updated"] = True

    async def fake_mark_confirmed(session, order):
        calls["mark_confirmed"] = True

    async def fake_mark_cancelled(session, order):
        calls["mark_cancelled"] = True

    async def fake_log_message(session, **kwargs):
        calls["logged"].append(kwargs)
        return _FakeMessageLog(id=len(calls["logged"]))

    monkeypatch.setattr(whatsapp_module.order_repo, "update_last_customer_message_at", fake_update_last_message)
    monkeypatch.setattr(whatsapp_module.order_repo, "mark_confirmed", fake_mark_confirmed)
    monkeypatch.setattr(whatsapp_module.order_repo, "mark_cancelled", fake_mark_cancelled)
    monkeypatch.setattr(whatsapp_module.whatsapp_repo, "log_message", fake_log_message)

    return calls


def _wire_matched_order(monkeypatch, order):
    import app.webhooks.whatsapp as whatsapp_module

    async def fake_get_pending(session, phone):
        return order

    monkeypatch.setattr(whatsapp_module.order_repo, "get_pending_confirmation_by_phone", fake_get_pending)


def _wire_no_matched_order(monkeypatch):
    import app.webhooks.whatsapp as whatsapp_module

    async def fake_get_pending(session, phone):
        return None

    monkeypatch.setattr(whatsapp_module.order_repo, "get_pending_confirmation_by_phone", fake_get_pending)


def test_subscription_verification_echoes_challenge(client):
    response = client.get(
        "/webhook/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "12345"},
    )
    assert response.status_code == 200
    assert response.text == "12345"


def test_subscription_verification_rejects_wrong_token(client):
    response = client.get(
        "/webhook/whatsapp",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "12345"},
    )
    assert response.status_code == 403


def test_post_with_valid_signature_accepted(client):
    body = json.dumps({"entry": []}).encode()
    response = client.post(
        "/webhook/whatsapp",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_post_with_invalid_signature_rejected(client):
    body = json.dumps({"entry": []}).encode()
    response = client.post(
        "/webhook/whatsapp",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body, secret="wrong")},
    )
    assert response.status_code == 401


def test_post_without_config_returns_503(client, monkeypatch):
    # `monkeypatch.delenv` alone isn't reliable here: pydantic-settings'
    # `env_file=".env"` reads the dotenv file directly, independent of
    # os.environ, so a real local `.env` (which a developer running
    # pytest per the README setup will have) still supplies the var after
    # delenv. Patching get_settings() directly simulates "secret truly
    # absent" regardless of what's on disk -- same fix as the equivalent
    # Shopify webhook test in tests/test_webhooks_shopify.py.
    import app.webhooks.whatsapp as whatsapp_module

    settings = whatsapp_module.get_settings()
    settings_without_secret = settings.model_copy(update={"whatsapp_app_secret": None})
    monkeypatch.setattr(whatsapp_module, "get_settings", lambda: settings_without_secret)

    body = json.dumps({"entry": []}).encode()
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})
    assert response.status_code == 503


def test_confirm_button_reply_marks_order_confirmed(client, monkeypatch, _wire_fakes):
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_confirmed"] is True
    assert _wire_fakes["mark_cancelled"] is False
    assert _wire_fakes["last_message_at_updated"] is True
    assert _wire_fakes["logged"][0]["confidence"] == 1.0
    assert _wire_fakes["logged"][0]["routed_to_human"] is False


def test_cancel_button_reply_marks_order_cancelled(client, monkeypatch, _wire_fakes):
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "cancel_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_cancelled"] is True
    assert _wire_fakes["mark_confirmed"] is False


def test_confirm_enqueues_courier_waybill_generation(client, monkeypatch, _wire_fakes):
    import app.tasks.courier_tasks as courier_tasks_module

    waybill_calls = []
    monkeypatch.setattr(
        courier_tasks_module.generate_waybill_for_order, "delay", lambda order_id: waybill_calls.append(order_id)
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert waybill_calls == [order.id]


def test_confirm_enqueues_supplier_order_placement(client, monkeypatch, _wire_fakes):
    import app.tasks.supplier_order_tasks as supplier_order_tasks_module

    supplier_calls = []
    monkeypatch.setattr(
        supplier_order_tasks_module.place_supplier_orders_for_order,
        "delay",
        lambda order_id: supplier_calls.append(order_id),
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert supplier_calls == [order.id]


def test_cancel_does_not_enqueue_supplier_order_placement(client, monkeypatch, _wire_fakes):
    import app.tasks.supplier_order_tasks as supplier_order_tasks_module

    supplier_calls = []
    monkeypatch.setattr(
        supplier_order_tasks_module.place_supplier_orders_for_order,
        "delay",
        lambda order_id: supplier_calls.append(order_id),
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "cancel_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert supplier_calls == []


def test_cancel_does_not_enqueue_courier_waybill_generation(client, monkeypatch, _wire_fakes):
    import app.tasks.courier_tasks as courier_tasks_module

    waybill_calls = []
    monkeypatch.setattr(
        courier_tasks_module.generate_waybill_for_order, "delay", lambda order_id: waybill_calls.append(order_id)
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "cancel_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert waybill_calls == []


def test_low_confidence_free_text_routes_to_human(client, monkeypatch, _wire_fakes):
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _text_message_payload("923001234567", "hmm not sure, maybe later?")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_confirmed"] is False
    assert _wire_fakes["mark_cancelled"] is False
    assert _wire_fakes["logged"][0]["routed_to_human"] is True


def test_low_confidence_free_text_enqueues_ai_conversation_reply(client, monkeypatch, _wire_fakes):
    """Module 7 extension: a route-to-human free-text message gets one shot at an AI reply before waiting on a human."""
    import app.tasks.conversation_tasks as conversation_tasks_module

    conversation_calls = []
    monkeypatch.setattr(
        conversation_tasks_module.generate_conversation_reply_task,
        "delay",
        lambda *a, **kw: conversation_calls.append(a),
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _text_message_payload("923001234567", "when will my order arrive?")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert len(conversation_calls) == 1
    enqueued_order_id, enqueued_log_id, enqueued_text = conversation_calls[0]
    assert enqueued_order_id == order.id
    assert enqueued_text == "when will my order arrive?"


def test_unrecognized_button_id_does_not_enqueue_ai_conversation_reply(client, monkeypatch, _wire_fakes):
    """An unrecognized button id has no natural-language question to answer -- skips straight to the human queue."""
    import app.tasks.conversation_tasks as conversation_tasks_module

    conversation_calls = []
    monkeypatch.setattr(
        conversation_tasks_module.generate_conversation_reply_task,
        "delay",
        lambda *a, **kw: conversation_calls.append(a),
    )

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "some_other_button")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert conversation_calls == []


def test_clear_confirm_free_text_confirms_order(client, monkeypatch, _wire_fakes):
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _text_message_payload("923001234567", "haan")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_confirmed"] is True


def test_no_matching_order_logs_and_routes_to_human(client, monkeypatch, _wire_fakes):
    _wire_no_matched_order(monkeypatch)

    body = _text_message_payload("923009999999", "confirm")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["logged"][0]["routed_to_human"] is True
    assert _wire_fakes["logged"][0].get("order_id") is None


def test_already_resolved_order_ignores_reply(client, monkeypatch, _wire_fakes):
    order = _FakeOrder(status=OrderStatus.CONFIRMED)
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_confirmed"] is False
    assert _wire_fakes["mark_cancelled"] is False


def test_redelivered_message_id_is_dropped_as_duplicate(client, monkeypatch, _wire_fakes):
    """
    CLAUDE.md: "every webhook handler ... is idempotent." Meta redelivers
    on anything short of a timely 200, same as Shopify -- a second
    delivery of the exact same message_id must not re-mark the order or
    fire a second ack/waybill enqueue.
    """
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order", message_id="wamid.redelivery-test-1")
    first = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})
    assert first.status_code == 200
    assert _wire_fakes["mark_confirmed"] is True

    _wire_fakes["mark_confirmed"] = False  # reset to prove the second delivery doesn't flip it again

    second = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})
    assert second.status_code == 200
    assert second.json()["status"] == "accepted"
    assert _wire_fakes["mark_confirmed"] is False


def test_two_distinct_messages_in_one_batch_both_processed(client, monkeypatch, _wire_fakes):
    """Distinct message_ids in the same delivery must each be processed once, not deduped against each other."""
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": "923001234567",
                                        "id": "wamid.batch-1",
                                        "type": "text",
                                        "text": {"body": "haan"},
                                    },
                                    {
                                        "from": "923001234567",
                                        "id": "wamid.batch-2",
                                        "type": "text",
                                        "text": {"body": "haan"},
                                    },
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert len(_wire_fakes["logged"]) == 2


def test_message_without_id_is_still_processed(client, monkeypatch, _wire_fakes):
    """No id to dedup on (not Meta's documented shape, but must fail open, not drop the message)."""
    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = json.dumps(
        {"entry": [{"changes": [{"value": {"messages": [{"from": "923001234567", "type": "text", "text": {"body": "haan"}}]}}]}]}
    ).encode()
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 200
    assert _wire_fakes["mark_confirmed"] is True


def test_redis_unreachable_at_claim_returns_clean_503(client, monkeypatch):
    """Day 25 failover-drill property, applied to the WhatsApp webhook: a Redis outage must return a clean 503."""
    import redis.exceptions

    import app.webhooks.whatsapp as whatsapp_module

    async def raising_claim(redis_client, message_id, *, namespace):
        raise redis.exceptions.ConnectionError("simulated Redis outage")

    monkeypatch.setattr(whatsapp_module, "claim_webhook_delivery", raising_claim)

    body = _button_reply_payload("923001234567", "confirm_order", message_id="wamid.redis-outage-1")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 503


def test_processing_failure_releases_idempotency_claim(client, monkeypatch, _wire_fakes, _fake_redis_claim):
    """
    A failure after claiming but before this message's own commit must
    release its claim -- otherwise a legitimate Meta retry of this exact
    delivery is silently swallowed as a duplicate of an attempt that never
    actually completed, same failover-drill property as the Shopify
    webhooks' equivalent test.
    """
    import app.webhooks.whatsapp as whatsapp_module

    async def failing_mark_confirmed(session, order):
        raise ConnectionError("simulated Postgres outage")

    monkeypatch.setattr(whatsapp_module.order_repo, "mark_confirmed", failing_mark_confirmed)

    order = _FakeOrder()
    _wire_matched_order(monkeypatch, order)

    body = _button_reply_payload("923001234567", "confirm_order", message_id="wamid.outage-release-1")
    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    assert response.status_code == 503
    assert "whatsapp:inbound:wamid.outage-release-1" not in _fake_redis_claim["seen"]


def test_second_message_failure_does_not_undo_or_duplicate_first_messages_enqueue(
    monkeypatch, client, _wire_fakes, _fake_redis_claim
):
    """
    Regression test for a real bug found on re-review: this route used
    to share one session and one commit across an entire batch, with
    each message's Celery enqueue happening *inside* the loop, before
    that shared commit. A later message's failure rolled back the whole
    transaction -- including an earlier message's already-enqueued ack,
    which by then referenced a DB write that had just been undone -- and
    released *all* claims in the batch, so Meta's retry would reprocess
    the earlier message too and enqueue a second, duplicate ack for it.

    Each message must now get its own independent commit-then-enqueue
    unit of work: the first message's success must be completely
    unaffected by the second message's failure.
    """
    import app.tasks.courier_tasks as courier_tasks_module
    import app.webhooks.whatsapp as whatsapp_module

    order_a = _FakeOrder(id=101)
    order_b = _FakeOrder(id=202)

    async def fake_get_pending(session, phone):
        return order_a if phone == "923001111111" else order_b

    monkeypatch.setattr(whatsapp_module.order_repo, "get_pending_confirmation_by_phone", fake_get_pending)

    async def fake_mark_confirmed(session, order):
        if order.id == order_b.id:
            raise ConnectionError("simulated Postgres outage for order_b only")

    monkeypatch.setattr(whatsapp_module.order_repo, "mark_confirmed", fake_mark_confirmed)

    ack_calls = []
    monkeypatch.setattr(
        whatsapp_module, "_enqueue_reply_tasks", lambda order_id, action: ack_calls.append((order_id, action))
    )
    monkeypatch.setattr(courier_tasks_module.generate_waybill_for_order, "delay", lambda *a, **kw: None)

    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": "923001111111",
                                        "id": "wamid.batch-fail-a",
                                        "type": "interactive",
                                        "interactive": {"type": "button_reply", "button_reply": {"id": "confirm_order", "title": "x"}},
                                    },
                                    {
                                        "from": "923002222222",
                                        "id": "wamid.batch-fail-b",
                                        "type": "interactive",
                                        "interactive": {"type": "button_reply", "button_reply": {"id": "confirm_order", "title": "x"}},
                                    },
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    response = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})

    # The whole request reports the failure...
    assert response.status_code == 503
    # ...but message A's ack was enqueued exactly once, unaffected by
    # message B's later failure -- not duplicated, not silently dropped.
    assert ack_calls == [(101, "confirm_order")]
    # Message A's claim stays put (it truly succeeded); only message B's
    # is released for a legitimate retry.
    assert "whatsapp:inbound:wamid.batch-fail-a" in _fake_redis_claim["seen"]
    assert "whatsapp:inbound:wamid.batch-fail-b" not in _fake_redis_claim["seen"]
