from decimal import Decimal

import httpx
import pytest

from app.core.config import Settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        SHOPIFY_STORE_DOMAIN="test-store.myshopify.com",
        SHOPIFY_ADMIN_API_TOKEN="shpat_test",
        SHOPIFY_ADMIN_API_VERSION="2025-01",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _install_transport(monkeypatch, handler):
    """Patches httpx.AsyncClient so ShopifyPublisher's `async with httpx.AsyncClient()` uses our MockTransport."""
    import app.integrations.shopify_admin as shopify_admin_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(shopify_admin_module.httpx, "AsyncClient", _client_factory)


@pytest.fixture(autouse=True)
def _always_allow_throttle(monkeypatch):
    """
    Day 2: ShopifyPublisher now consumes a Redis token bucket slot before
    every outbound call. Always-allow by default so every pre-existing
    test here keeps exercising HMAC/GraphQL/retry logic without needing
    a live Redis; dedicated tests below exercise the throttle itself by
    overriding this.
    """
    import app.integrations.shopify_admin as shopify_admin_module

    async def _always_allow(*a, **kw):
        return True

    monkeypatch.setattr(shopify_admin_module, "try_consume", _always_allow)


def _publisher(**overrides) -> ShopifyPublisher:
    return ShopifyPublisher(_settings(**overrides), redis_client=object())


@pytest.mark.asyncio
async def test_publish_product_happy_path(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productUpdate": {
                            "product": {"id": "gid://shopify/Product/123", "status": "ACTIVE"},
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/999"}]}}}},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "productVariantsBulkUpdate": {
                        "productVariants": [{"id": "gid://shopify/ProductVariant/999", "price": "16.99"}],
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    shopify_product_id = await publisher.publish_product(
        shopify_product_id="123",
        title="Fast Wireless Charger",
        bullet_points=["Fast charging", "Compact"],
        seo_search_terms=["charger"],
        listed_price=Decimal("16.99"),
    )

    assert shopify_product_id == "gid://shopify/Product/123"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_product_update_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "productUpdate": {
                        "product": None,
                        "userErrors": [{"field": ["title"], "message": "Title can't be blank"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="userErrors"):
        await publisher.publish_product(
            shopify_product_id="123",
            title="",
            bullet_points=["a"],
            seo_search_terms=["b"],
            listed_price=Decimal("1.00"),
        )


@pytest.mark.asyncio
async def test_no_variants_raises(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}},
            )
        return httpx.Response(200, json={"data": {"product": {"variants": {"nodes": []}}}})

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="no variants"):
        await publisher.publish_product(
            shopify_product_id="123",
            title="Title",
            bullet_points=["a"],
            seo_search_terms=["b"],
            listed_price=Decimal("1.00"),
        )


@pytest.mark.asyncio
async def test_5xx_is_retried_then_succeeds(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream unavailable")
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}},
            )
        if len(calls) == 3:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/999"}]}}}},
            )
        return httpx.Response(
            200,
            json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    # Speed the test up -- don't wait through real exponential backoff delays.
    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    publisher = _publisher()
    shopify_product_id = await publisher.publish_product(
        shopify_product_id="123",
        title="Title",
        bullet_points=["a"],
        seo_search_terms=["b"],
        listed_price=Decimal("1.00"),
    )
    assert shopify_product_id == "gid://shopify/Product/123"
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_persistent_5xx_exhausts_retries_and_raises_shopify_admin_error(monkeypatch):
    """
    Day 25 failover drill: retry_with_backoff re-raises the last
    RetryableError once max_attempts is exhausted -- _post_graphql must
    convert that into ShopifyAdminError, the one exception type
    app.tasks.product_pipeline actually catches around the publish step.
    Before this fix, a persistent Shopify outage crashed the Celery task
    outright instead of cleanly marking the product enrichment_failed.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    _install_transport(monkeypatch, handler)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    publisher = _publisher()
    with pytest.raises(ShopifyAdminError, match="exhausted retries"):
        await publisher.publish_product(
            shopify_product_id="123",
            title="Title",
            bullet_points=["a"],
            seo_search_terms=["b"],
            listed_price=Decimal("1.00"),
        )


def test_missing_config_raises_at_construction():
    settings = _settings(SHOPIFY_STORE_DOMAIN=None, SHOPIFY_ADMIN_API_TOKEN=None)
    with pytest.raises(ShopifyAdminError):
        ShopifyPublisher(settings, redis_client=object())


@pytest.mark.asyncio
async def test_update_price_happy_path(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/999"}]}}}},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "productVariantsBulkUpdate": {
                        "productVariants": [{"id": "gid://shopify/ProductVariant/999", "price": "29.99"}],
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    await publisher.update_price(shopify_product_id="123", listed_price=Decimal("29.99"))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_update_price_no_variants_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"product": {"variants": {"nodes": []}}}})

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="no variants"):
        await publisher.update_price(shopify_product_id="123", listed_price=Decimal("29.99"))


@pytest.mark.asyncio
async def test_update_price_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        calls_seen = getattr(handler, "_calls", 0) + 1
        handler._calls = calls_seen
        if calls_seen == 1:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/999"}]}}}},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "productVariantsBulkUpdate": {
                        "productVariants": [],
                        "userErrors": [{"field": ["price"], "message": "Price is invalid"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="userErrors"):
        await publisher.update_price(shopify_product_id="123", listed_price=Decimal("-1"))


@pytest.mark.asyncio
async def test_set_availability_to_draft(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.read())
        return httpx.Response(
            200,
            json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123", "status": "DRAFT"}, "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    await publisher.set_availability(shopify_product_id="123", is_available=False)
    assert len(calls) == 1
    assert b"DRAFT" in calls[0]


@pytest.mark.asyncio
async def test_set_availability_to_active(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        assert b"ACTIVE" in body
        return httpx.Response(
            200,
            json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123", "status": "ACTIVE"}, "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    await publisher.set_availability(shopify_product_id="123", is_available=True)


@pytest.mark.asyncio
async def test_set_availability_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"productUpdate": {"product": None, "userErrors": [{"field": ["status"], "message": "bad status"}]}}},
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="userErrors"):
        await publisher.set_availability(shopify_product_id="123", is_available=False)


@pytest.mark.asyncio
async def test_throttled_request_is_retried_then_succeeds(monkeypatch):
    """
    Day 2: a locally-throttled call reuses the exact same retry-with-
    backoff machinery as a real Shopify 429 -- denied once, then allowed,
    should behave identically to a transient server error that recovers.
    """
    import app.integrations.shopify_admin as shopify_admin_module

    calls = {"n": 0}

    async def _deny_once_then_allow(*a, **kw):
        calls["n"] += 1
        return calls["n"] > 1

    monkeypatch.setattr(shopify_admin_module, "try_consume", _deny_once_then_allow)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    await publisher.set_availability(shopify_product_id="123", is_available=True)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_persistently_throttled_request_exhausts_retries_and_raises(monkeypatch):
    import app.integrations.shopify_admin as shopify_admin_module

    async def _always_deny(*a, **kw):
        return False

    monkeypatch.setattr(shopify_admin_module, "try_consume", _always_deny)

    import app.core.retry as retry_module

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("should never reach Shopify -- request should be throttled before sending")

    _install_transport(monkeypatch, handler)
    publisher = _publisher()

    with pytest.raises(ShopifyAdminError, match="exhausted retries"):
        await publisher.set_availability(shopify_product_id="123", is_available=True)


@pytest.mark.asyncio
async def test_throttle_uses_configured_capacity_and_refill(monkeypatch):
    import app.integrations.shopify_admin as shopify_admin_module

    captured = {}

    async def _capture_and_allow(redis_client, key, *, capacity, refill_per_second, now, **kw):
        captured["capacity"] = capacity
        captured["refill_per_second"] = refill_per_second
        captured["key"] = key
        return True

    monkeypatch.setattr(shopify_admin_module, "try_consume", _capture_and_allow)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    settings = _settings(
        SHOPIFY_ADMIN_TOKEN_BUCKET_CAPACITY=7, SHOPIFY_ADMIN_TOKEN_BUCKET_REFILL_PER_SECOND=1.5
    )
    publisher = ShopifyPublisher(settings, redis_client=object())

    await publisher.set_availability(shopify_product_id="123", is_available=True)

    assert captured["capacity"] == 7
    assert captured["refill_per_second"] == 1.5
    assert captured["key"] == "shopify_admin:api_throttle"


@pytest.mark.asyncio
async def test_create_product_happy_path_uses_variant_from_create_response(monkeypatch):
    """
    Distinct from publish_product: create_product must get the new
    variant's GID directly from productCreate's own response (Shopify
    auto-creates one default variant), never a separate
    productDefaultVariant query round-trip -- there's nothing to query
    yet since the product didn't exist before this call.
    """
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        calls.append(body)
        if len(calls) == 1:
            assert b"productCreate" in body
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productCreate": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "status": "ACTIVE",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        assert b"productVariantsBulkUpdate" in body
        return httpx.Response(
            200,
            json={
                "data": {
                    "productVariantsBulkUpdate": {
                        "productVariants": [{"id": "gid://shopify/ProductVariant/777", "price": "19.99"}],
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    product_gid = await _publisher().create_product(
        title="Wireless Charging Pad",
        bullet_points=["Fast charging", "Compact"],
        seo_search_terms=["wireless charger"],
        listed_price=Decimal("19.99"),
        image_urls=["https://cdn.example.com/a.jpg"],
    )

    assert product_gid == "gid://shopify/Product/555"
    assert len(calls) == 2
    import json

    create_variables = json.loads(calls[0])["variables"]
    assert create_variables["input"]["title"] == "Wireless Charging Pad"
    # `ProductInput` has no `images` field on this API version (confirmed
    # via live schema introspection) -- image_urls is accepted but never
    # sent, even when supplied, rather than emitting an invalid field.
    assert "images" not in create_variables["input"]


@pytest.mark.asyncio
async def test_create_product_without_image_urls_omits_images_field(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.read())["variables"])
        if len(calls) == 1:
            assert "images" not in calls[0]["input"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productCreate": {
                            "product": {
                                "id": "gid://shopify/Product/1",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Plain Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
    )
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_create_product_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "productCreate": {
                        "product": None,
                        "userErrors": [{"field": ["title"], "message": "can't be blank"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="productCreate userErrors"):
        await _publisher().create_product(
            title="", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
        )


@pytest.mark.asyncio
async def test_create_product_with_no_default_variant_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "productCreate": {
                        "product": {"id": "gid://shopify/Product/999", "variants": {"nodes": []}},
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="no default variant"):
        await _publisher().create_product(
            title="Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
        )


@pytest.mark.asyncio
async def test_add_fulfillment_tracking_happy_path(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if len(calls) == 1:
            assert "orderFulfillmentOrders" in body["query"]
            assert body["variables"] == {"id": "gid://shopify/Order/900123"}
            return httpx.Response(
                200,
                json={
                    "data": {
                        "order": {
                            "fulfillmentOrders": {
                                "nodes": [
                                    {"id": "gid://shopify/FulfillmentOrder/1", "status": "CLOSED"},
                                    {"id": "gid://shopify/FulfillmentOrder/2", "status": "OPEN"},
                                ]
                            }
                        }
                    }
                },
            )
        assert "fulfillmentCreateV2" in body["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentCreateV2": {
                        "fulfillment": {"id": "gid://shopify/Fulfillment/1", "status": "SUCCESS"},
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    await _publisher().add_fulfillment_tracking(
        shopify_order_id="900123", tracking_number="TRACK123", tracking_carrier="CJPacket"
    )

    assert len(calls) == 2
    fulfillment_input = calls[1]["variables"]["fulfillment"]
    # Only the OPEN fulfillment order is used -- the CLOSED one is skipped.
    assert fulfillment_input["lineItemsByFulfillmentOrder"] == [
        {"fulfillmentOrderId": "gid://shopify/FulfillmentOrder/2"}
    ]
    assert fulfillment_input["trackingInfo"] == {"number": "TRACK123", "company": "CJPacket"}
    assert fulfillment_input["notifyCustomer"] is False


@pytest.mark.asyncio
async def test_add_fulfillment_tracking_no_carrier_omits_company(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "order": {
                            "fulfillmentOrders": {
                                "nodes": [{"id": "gid://shopify/FulfillmentOrder/9", "status": "OPEN"}]
                            }
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentCreateV2": {
                        "fulfillment": {"id": "gid://shopify/Fulfillment/1", "status": "SUCCESS"},
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    await _publisher().add_fulfillment_tracking(
        shopify_order_id="900123", tracking_number="TRACK123", tracking_carrier=None
    )

    assert calls[1]["variables"]["fulfillment"]["trackingInfo"] == {"number": "TRACK123"}


@pytest.mark.asyncio
async def test_add_fulfillment_tracking_no_open_fulfillment_orders_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "order": {
                        "fulfillmentOrders": {
                            "nodes": [{"id": "gid://shopify/FulfillmentOrder/1", "status": "CLOSED"}]
                        }
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="no open fulfillment orders"):
        await _publisher().add_fulfillment_tracking(
            shopify_order_id="900123", tracking_number="TRACK123", tracking_carrier=None
        )


@pytest.mark.asyncio
async def test_add_fulfillment_tracking_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        if b"orderFulfillmentOrders" in body:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "order": {
                            "fulfillmentOrders": {
                                "nodes": [{"id": "gid://shopify/FulfillmentOrder/1", "status": "OPEN"}]
                            }
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "fulfillmentCreateV2": {
                        "fulfillment": None,
                        "userErrors": [{"field": ["trackingInfo"], "message": "invalid"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="fulfillmentCreateV2 userErrors"):
        await _publisher().add_fulfillment_tracking(
            shopify_order_id="900123", tracking_number="TRACK123", tracking_carrier=None
        )



# --- Module 4 (AI creative -- content extension) -----------------------
#
# Image/alt-text attachment (image_urls/image_alt_texts on create_product,
# image_alt_texts on publish_product) is currently a documented no-op --
# confirmed via live schema introspection against a real dev store
# (2026-07-13) that neither `ProductInput` nor `Product` has an `images`
# field at all on this pinned API version (Shopify moved product media
# to a separate `media`/`Media` model). These tests assert the honest
# behavior: the core product still gets created/updated correctly, and
# no request is ever sent for the broken `images` field.


@pytest.mark.asyncio
async def test_create_product_sets_seo_and_body_html_ignores_images(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productCreate": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
        )

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Wireless Charging Pad",
        bullet_points=["Fast charging"],
        seo_search_terms=["wireless charger"],
        listed_price=Decimal("19.99"),
        image_urls=["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"],
        meta_title="Wireless Charging Pad - Fast & Compact",
        meta_description="A fast, compact wireless charging pad for all Qi-enabled phones.",
        image_alt_texts=["Front view of charging pad"],
        faqs=[{"question": "Is it fast?", "answer": "Yes, 15W fast charging."}],
    )

    create_variables = calls[0]["variables"]
    assert create_variables["input"]["seo"] == {
        "title": "Wireless Charging Pad - Fast & Compact",
        "description": "A fast, compact wireless charging pad for all Qi-enabled phones.",
    }
    assert "images" not in create_variables["input"]
    assert "Frequently Asked Questions" in create_variables["input"]["descriptionHtml"]
    assert "Is it fast?" in create_variables["input"]["descriptionHtml"]


@pytest.mark.asyncio
async def test_create_product_without_meta_or_faqs_omits_seo_and_faq_section(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productCreate": {
                            "product": {
                                "id": "gid://shopify/Product/1",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        return httpx.Response(
            200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
        )

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Plain Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
    )

    create_variables = calls[0]["variables"]
    assert "seo" not in create_variables["input"]
    assert "Frequently Asked Questions" not in create_variables["input"]["descriptionHtml"]


@pytest.mark.asyncio
async def test_publish_product_sets_seo_and_never_queries_images(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productUpdate" in body["query"] and "input" in body["variables"] and "seo" in body["variables"]["input"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productUpdate": {
                            "product": {"id": "gid://shopify/Product/123", "status": "ACTIVE"},
                            "userErrors": [],
                        }
                    }
                },
            )
        if "productDefaultVariant" in body["query"]:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]}}}},
            )
        assert "productVariantsBulkUpdate" in body["query"]
        return httpx.Response(
            200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
        )

    _install_transport(monkeypatch, handler)
    await _publisher().publish_product(
        shopify_product_id="123",
        title="Widget",
        bullet_points=["a", "b"],
        seo_search_terms=["x"],
        listed_price=Decimal("19.99"),
        meta_title="Widget - Great Value",
        meta_description="A great widget for everyday use, built to last.",
        image_alt_texts=["Widget front view"],
        faqs=[{"question": "Is it durable?", "answer": "Yes, built to last."}],
    )

    assert len(calls) == 3  # productUpdate, productDefaultVariant, productVariantsBulkUpdate -- never productImages/altText
    assert not any("productImages" in c["query"] or "productUpdateImageAltText" in c["query"] for c in calls)

    update_call = next(c for c in calls if "productUpdate(" in c["query"] and "seo" in c["variables"]["input"])
    assert update_call["variables"]["input"]["seo"]["title"] == "Widget - Great Value"
    assert "Frequently Asked Questions" in update_call["variables"]["input"]["descriptionHtml"]
