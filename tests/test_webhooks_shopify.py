from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.services.fraud import RiskTag

WEBHOOK_SECRET = "test-shopify-secret"


def _sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _product_payload(product_id: int = 123, **overrides) -> bytes:
    payload = {
        "id": product_id,
        "title": "Wireless Charger",
        "body_html": "<p>Fast wireless charging pad</p>",
        "product_type": "electronics",
        "tags": "market:international",
        "images": [{"src": "https://cdn.example.com/img.jpg"}],
        "variants": [{"price": "5.00"}],
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def _order_payload(order_id: int = 987, **overrides) -> bytes:
    payload = {
        "id": order_id,
        "currency": "USD",
        "total_price": "29.99",
        "customer": {"phone": "+14155551234"},
        "shipping_address": {"address1": "1 Market St", "city": "SF", "phone": "+14155551234"},
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("SHOPIFY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    from app.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def _fake_redis_claim(monkeypatch):
    """
    Fakes the idempotency claim so these tests exercise HMAC + routing
    logic without a live Redis. A dict keyed by webhook_id stands in for
    the SETNX behavior. Also fakes the Day 25 failover-drill release
    path (release_webhook_delivery / remove_recorded_order) the same
    way, so tests can assert a failed delivery's claim was actually
    released rather than needing a real Redis client's .delete/.zrem.
    """
    import app.webhooks.shopify as shopify_module

    seen: set[str] = set()
    removed_fingerprints: list[tuple] = []

    async def fake_claim(redis_client, webhook_id, *, namespace):
        key = f"{namespace}:{webhook_id}"
        if key in seen:
            return False
        seen.add(key)
        return True

    async def fake_release(redis_client, webhook_id, *, namespace):
        seen.discard(f"{namespace}:{webhook_id}")

    async def fake_remove_recorded_order(redis_client, fingerprint, *, market):
        removed_fingerprints.append((fingerprint.order_id, market))

    monkeypatch.setattr(shopify_module, "claim_webhook_delivery", fake_claim)
    monkeypatch.setattr(shopify_module, "release_webhook_delivery", fake_release)
    monkeypatch.setattr(shopify_module, "remove_recorded_order", fake_remove_recorded_order)
    monkeypatch.setattr(shopify_module, "get_redis", lambda: object())

    return {"seen": seen, "removed_fingerprints": removed_fingerprints}


class _FakeProduct:
    id = 1


class _FakeAsyncSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def _fake_pipeline_wiring(monkeypatch):
    """
    Fakes DB persistence and Celery task enqueue so these tests exercise
    HMAC + payload-parsing + routing logic without a live Postgres or
    Celery broker -- same rationale as _fake_redis_claim above. Real
    persistence is covered by the repository-layer tests against a live
    Postgres in CI (see tests/test_repositories.py).

    Env vars are set here (not just in the `client` fixture) because this
    fixture imports app.tasks.product_pipeline, which imports
    app.core.celery_app, which calls get_settings() at module import time.
    Autouse fixtures run before explicitly-requested ones, so without this,
    that import would populate the lru_cache'd Settings before `client`
    gets a chance to set DATABASE_URL/REDIS_URL/SHOPIFY_WEBHOOK_SECRET,
    silently poisoning every get_settings() call for the rest of the test.
    """
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("SHOPIFY_WEBHOOK_SECRET", WEBHOOK_SECRET)

    import app.tasks.product_pipeline as pipeline_module
    import app.webhooks.shopify as shopify_module

    async def fake_upsert(session, **kwargs):
        return _FakeProduct()

    monkeypatch.setattr(shopify_module, "get_sessionmaker", lambda: (lambda: _FakeAsyncSession()))
    monkeypatch.setattr(shopify_module.product_repo, "upsert_ingested_product", fake_upsert)
    monkeypatch.setattr(pipeline_module.process_product_created, "delay", lambda *a, **kw: None)

    async def fake_get_blacklist(session):
        return set()

    async def fake_check_and_record_order(redis_client, fingerprint, *, market, blacklisted_phones):
        return RiskTag.CLEAR, None

    class _FakeOrder:
        id = 42

    async def fake_create_order(session, **kwargs):
        return _FakeOrder()

    class _FakeLineItem:
        def __init__(self, parsed):
            self.source_product_id = parsed.source_product_id
            self.vendor = parsed.vendor
            self.quantity = parsed.quantity
            self.unit_price = parsed.unit_price
            self.unit_cost = None  # no real Product table in this fake env -- always "unknown cost"

    async def fake_create_line_items(session, order_id, parsed_items):
        return [_FakeLineItem(p) for p in parsed_items]

    fulfillment_summary_calls = []

    async def fake_apply_fulfillment_summary(session, order, **kwargs):
        fulfillment_summary_calls.append(kwargs)

    monkeypatch.setattr(shopify_module.blacklist_repo, "get_all_normalized_phones", fake_get_blacklist)
    monkeypatch.setattr(shopify_module, "check_and_record_order", fake_check_and_record_order)
    monkeypatch.setattr(shopify_module.order_repo, "create_order", fake_create_order)
    monkeypatch.setattr(shopify_module.order_repo, "apply_fulfillment_summary", fake_apply_fulfillment_summary)
    monkeypatch.setattr(shopify_module.order_line_item_repo, "create_line_items", fake_create_line_items)

    return {"fulfillment_summary_calls": fulfillment_summary_calls}


def test_valid_signature_accepted(client):
    body = _product_payload()
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": _sign(body),
            "X-Shopify-Webhook-Id": "delivery-1",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_invalid_signature_rejected(client):
    body = _product_payload()
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": _sign(body, secret="wrong-secret"),
            "X-Shopify-Webhook-Id": "delivery-2",
        },
    )
    assert response.status_code == 401


def test_missing_signature_rejected(client):
    body = _product_payload()
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={"X-Shopify-Webhook-Id": "delivery-3"},
    )
    assert response.status_code == 401


def test_duplicate_delivery_ignored(client):
    body = _product_payload()
    headers = {
        "X-Shopify-Hmac-Sha256": _sign(body),
        "X-Shopify-Webhook-Id": "delivery-repeat",
    }
    first = client.post("/webhook/product-created", content=body, headers=headers)
    second = client.post("/webhook/product-created", content=body, headers=headers)

    assert first.json()["status"] == "accepted"
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate_ignored"


def test_missing_secret_config_returns_503(client, monkeypatch):
    # `monkeypatch.delenv` alone isn't reliable here: pydantic-settings'
    # `env_file=".env"` reads the dotenv file directly, independent of
    # os.environ, so a real local `.env` (which a developer running
    # pytest per the README setup will have) would still supply the var
    # after delenv. Patching get_settings() directly is the only way to
    # simulate "secret truly absent" regardless of what's on disk.
    import app.webhooks.shopify as shopify_module

    settings = shopify_module.get_settings()
    settings_without_secret = settings.model_copy(update={"shopify_webhook_secret": None})
    monkeypatch.setattr(shopify_module, "get_settings", lambda: settings_without_secret)

    body = _product_payload(product_id=1)
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "delivery-x"},
    )
    assert response.status_code == 503


def test_product_missing_variants_rejected(client):
    body = _product_payload(product_id=124, variants=[])
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "delivery-novariant"},
    )
    assert response.status_code == 400


def test_order_created_valid_signature_accepted(client):
    body = _order_payload()
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": _sign(body),
            "X-Shopify-Webhook-Id": "order-delivery-1",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "risk_tag": "clear"}


def test_order_created_missing_phone_rejected(client):
    body = _order_payload(order_id=988, customer={}, shipping_address={"address1": "x", "city": "y"})
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "order-delivery-2"},
    )
    assert response.status_code == 400


def test_order_created_invalid_signature_rejected(client):
    body = _order_payload(order_id=989)
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": _sign(body, secret="wrong-secret"),
            "X-Shopify-Webhook-Id": "order-delivery-3",
        },
    )
    assert response.status_code == 401


def test_order_with_no_line_items_skips_profitability_calc(client, _fake_pipeline_wiring):
    body = _order_payload(order_id=990)
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "order-delivery-4"},
    )
    assert response.status_code == 200
    assert _fake_pipeline_wiring["fulfillment_summary_calls"] == []


def test_single_vendor_order_computes_profitability(client, _fake_pipeline_wiring):
    body = _order_payload(
        order_id=991,
        line_items=[{"product_id": 111, "vendor": "VendorA", "quantity": 2, "price": "10.00"}],
    )
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "order-delivery-5"},
    )
    assert response.status_code == 200
    calls = _fake_pipeline_wiring["fulfillment_summary_calls"]
    assert len(calls) == 1
    assert calls[0]["fulfillment_group_count"] == 1
    # unit_cost is unknown in this fake environment (no real Product
    # lookup) -- net profit must be None, never a silent zero/guess.
    assert calls[0]["estimated_net_profit"] is None


def test_multi_vendor_order_reports_correct_group_count(client, _fake_pipeline_wiring):
    body = _order_payload(
        order_id=992,
        line_items=[
            {"product_id": 111, "vendor": "VendorA", "quantity": 1, "price": "10.00"},
            {"product_id": 222, "vendor": "VendorB", "quantity": 1, "price": "20.00"},
            {"product_id": 333, "vendor": "VendorC", "quantity": 1, "price": "30.00"},
        ],
    )
    response = client.post(
        "/webhook/order-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "order-delivery-6"},
    )
    assert response.status_code == 200
    calls = _fake_pipeline_wiring["fulfillment_summary_calls"]
    assert calls[0]["fulfillment_group_count"] == 3


def test_product_created_db_failure_releases_idempotency_claim(
    client, monkeypatch, _fake_pipeline_wiring, _fake_redis_claim
):
    """
    Day 25 failover drill: a downstream failure (simulating Postgres
    becoming unreachable) between the idempotency claim and commit must
    release the claim, not leave it poisoned for the delivery's full 24h
    TTL -- otherwise Shopify's retry of this exact delivery would be
    silently dropped as a duplicate of a delivery that never actually
    processed, permanently losing the product.
    """
    import app.webhooks.shopify as shopify_module

    async def failing_upsert(session, **kwargs):
        raise ConnectionError("simulated Postgres outage")

    monkeypatch.setattr(shopify_module.product_repo, "upsert_ingested_product", failing_upsert)

    body = _product_payload()
    headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "outage-delivery-1"}
    response = client.post("/webhook/product-created", content=body, headers=headers)

    assert response.status_code == 503
    assert "shopify:product-created:outage-delivery-1" not in _fake_redis_claim["seen"]


def test_product_created_retry_after_outage_is_processed_not_dropped(
    client, monkeypatch, _fake_pipeline_wiring, _fake_redis_claim
):
    """Follows on from the test above: once the outage clears, the retried delivery must actually process."""
    import app.webhooks.shopify as shopify_module

    call_count = {"n": 0}
    real_fake_product = _FakeProduct()

    async def flaky_upsert(session, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ConnectionError("simulated Postgres outage")
        return real_fake_product

    monkeypatch.setattr(shopify_module.product_repo, "upsert_ingested_product", flaky_upsert)

    body = _product_payload()
    headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "outage-delivery-2"}

    first = client.post("/webhook/product-created", content=body, headers=headers)
    assert first.status_code == 503

    second = client.post("/webhook/product-created", content=body, headers=headers)
    assert second.status_code == 200
    assert second.json()["status"] == "accepted"
    assert call_count["n"] == 2


def test_order_created_db_failure_releases_idempotency_and_fraud_window(
    client, monkeypatch, _fake_pipeline_wiring, _fake_redis_claim
):
    """
    Same failover-drill property as the product-created test above, plus
    the order-created route's extra Redis side effect: check_and_record_order
    unconditionally records the candidate into the fraud dedup window
    before persistence -- a failed retry must undo that too, or a retry
    of the same delivery would match against its own failed attempt and
    be incorrectly flagged as a duplicate order.
    """
    import app.webhooks.shopify as shopify_module

    async def failing_create_order(session, **kwargs):
        raise ConnectionError("simulated Postgres outage")

    monkeypatch.setattr(shopify_module.order_repo, "create_order", failing_create_order)

    body = _order_payload(order_id=993)
    headers = {"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "order-outage-delivery-1"}
    response = client.post("/webhook/order-created", content=body, headers=headers)

    assert response.status_code == 503
    assert "shopify:order-created:order-outage-delivery-1" not in _fake_redis_claim["seen"]
    assert _fake_redis_claim["removed_fingerprints"] == [("993", "international")]


def test_product_created_redis_unreachable_at_claim_returns_clean_503(client, monkeypatch):
    """
    Day 25 failover drill: a Redis outage at the very first dependency
    touch (the idempotency claim) must return a clean, logged 503 --
    not a bare "Internal Server Error" 500 with a leaked traceback, which
    is what happened before _claim_or_503 wrapped this call.
    """
    import redis.exceptions

    import app.webhooks.shopify as shopify_module

    async def raising_claim(redis_client, webhook_id, *, namespace):
        raise redis.exceptions.ConnectionError("simulated Redis outage")

    monkeypatch.setattr(shopify_module, "claim_webhook_delivery", raising_claim)

    body = _product_payload()
    response = client.post(
        "/webhook/product-created",
        content=body,
        headers={"X-Shopify-Hmac-Sha256": _sign(body), "X-Shopify-Webhook-Id": "redis-outage-1"},
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "temporarily unavailable"}
