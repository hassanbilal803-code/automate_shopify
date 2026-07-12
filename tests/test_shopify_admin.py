from decimal import Decimal

import httpx
import pytest

from app.core.config import Settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.schemas.enrichment import ProductCategory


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


_ONLINE_STORE_PUBLICATION_ID = "gid://shopify/Publication/1"


def _publications_response() -> httpx.Response:
    """Mock response for the `publications` query create_product/publish_product now issue at the end of every call."""
    return httpx.Response(
        200,
        json={"data": {"publications": {"nodes": [{"id": _ONLINE_STORE_PUBLICATION_ID, "name": "Online Store"}]}}},
    )


def _publishable_publish_response() -> httpx.Response:
    return httpx.Response(200, json={"data": {"publishablePublish": {"userErrors": []}}})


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
        if len(calls) == 3:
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
        if len(calls) == 4:
            return _publications_response()
        return _publishable_publish_response()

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
    assert len(calls) == 5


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
        if len(calls) == 4:
            return httpx.Response(
                200,
                json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
            )
        if len(calls) == 5:
            return _publications_response()
        return _publishable_publish_response()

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
    assert len(calls) == 6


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
    variant's GID directly from productSet's own response (Shopify
    auto-creates one default variant since `variants` is never in the
    input), never a separate productDefaultVariant query round-trip --
    there's nothing to query yet since the product didn't exist before
    this call.
    """
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        calls.append(body)
        if len(calls) == 1:
            assert b"productSet" in body
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productSet": {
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
        if len(calls) == 2:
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
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    product_gid = await _publisher().create_product(
        title="Wireless Charging Pad",
        bullet_points=["Fast charging", "Compact"],
        seo_search_terms=["wireless charger"],
        listed_price=Decimal("19.99"),
        image_urls=["https://cdn.example.com/a.jpg"],
    )

    assert product_gid == "gid://shopify/Product/555"
    assert len(calls) == 4
    import json

    create_variables = json.loads(calls[0])["variables"]
    assert create_variables["input"]["title"] == "Wireless Charging Pad"
    # `ProductSetInput.files` (confirmed via live schema introspection) is
    # the real way to attach media -- one entry per image_url, no
    # identifier (this is a create, not an update).
    assert create_variables["input"]["files"] == [
        {"originalSource": "https://cdn.example.com/a.jpg", "contentType": "IMAGE"}
    ]
    assert create_variables.get("identifier") is None


@pytest.mark.asyncio
async def test_create_product_without_image_urls_omits_files_field(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.read())["variables"])
        if len(calls) == 1:
            assert "files" not in calls[0]["input"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/1",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Plain Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
    )
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_create_product_user_errors_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "productSet": {
                        "product": None,
                        "userErrors": [{"field": ["title"], "message": "can't be blank"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="productSet userErrors"):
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
                    "productSet": {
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
async def test_create_product_raises_when_online_store_publication_not_found(monkeypatch):
    """
    A store with no "Online Store" channel at all (renamed, deleted, or a
    store type that genuinely doesn't have one) must fail loudly, not
    silently skip channel publishing and report the product as fully
    successful when it's genuinely still invisible.
    """
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.read())
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/1",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        return httpx.Response(
            200, json={"data": {"publications": {"nodes": [{"id": "gid://shopify/Publication/9", "name": "Shop"}]}}}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="no 'Online Store' publication found"):
        await _publisher().create_product(
            title="Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
        )
    assert len(calls) == 3  # never reaches publishablePublish


@pytest.mark.asyncio
async def test_publish_product_raises_on_publishable_publish_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        if "productUpdate" in body["query"]:
            return httpx.Response(
                200,
                json={"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}},
            )
        if "productDefaultVariant" in body["query"]:
            return httpx.Response(
                200,
                json={"data": {"product": {"variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]}}}},
            )
        if "productVariantsBulkUpdate" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if "publications" in body["query"]:
            return _publications_response()
        return httpx.Response(
            200,
            json={
                "data": {
                    "publishablePublish": {
                        "userErrors": [{"field": ["id"], "message": "product is not publishable"}]
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="publishablePublish userErrors"):
        await _publisher().publish_product(
            shopify_product_id="123",
            title="Widget",
            bullet_points=["a"],
            seo_search_terms=["x"],
            listed_price=Decimal("9.99"),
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
# Image/alt-text attachment on create_product is real (via productSet's
# `files` input -- confirmed via live schema introspection against a
# real dev store, and live-verified end-to-end: a real product with a
# real image genuinely published). publish_product's image_alt_texts
# remains a documented no-op for the distinct reason in its own
# docstring (AutoDS-imported products' existing images have no
# originalSource this app captured to re-send).


@pytest.mark.asyncio
async def test_create_product_sets_inventory_item_cost_for_profit_calculator(monkeypatch):
    """
    Shopify admin's own Cost/Profit/Margin display reads
    `InventoryItem.cost`, set via `productVariantsBulkUpdate`'s
    `inventoryItem.cost` -- found genuinely missing live (a real
    published product showed `Cost -- Profit -- Margin --`). `cost` here
    is the supplier's raw per-item cost, distinct from `listed_price`.
    """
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Wireless Charging Pad",
        bullet_points=["Fast charging"],
        seo_search_terms=["wireless charger"],
        listed_price=Decimal("19.99"),
        cost=Decimal("6.50"),
    )

    price_variables = calls[1]["variables"]
    assert price_variables["variants"] == [
        {
            "id": "gid://shopify/ProductVariant/777",
            "price": "19.99",
            "inventoryPolicy": "CONTINUE",
            "inventoryItem": {"cost": "6.50", "tracked": True},
        }
    ]


@pytest.mark.asyncio
async def test_create_product_without_cost_still_sets_tracking(monkeypatch):
    """
    `cost=None` (a caller with no cost figure at hand) still gets real
    inventory tracking -- tracking and cost are independent, unlike the
    old behavior where the whole `inventoryItem` dict was only ever
    built when `cost` was given.
    """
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Wireless Charging Pad", bullet_points=["Fast charging"], seo_search_terms=["x"], listed_price=Decimal("19.99")
    )

    price_variables = calls[1]["variables"]
    assert price_variables["variants"] == [
        {
            "id": "gid://shopify/ProductVariant/777",
            "price": "19.99",
            "inventoryPolicy": "CONTINUE",
            "inventoryItem": {"tracked": True},
        }
    ]


@pytest.mark.asyncio
async def test_build_variant_bulk_input_track_inventory_false_omits_tracking_fields(monkeypatch):
    """`track_inventory=False` (the parameter's own default) preserves the pre-tracking-feature shape exactly."""
    variant = _publisher()._build_variant_bulk_input(
        variant_gid="gid://shopify/ProductVariant/777", listed_price=Decimal("19.99"), cost=None
    )
    assert variant == {"id": "gid://shopify/ProductVariant/777", "price": "19.99"}

    variant_with_cost = _publisher()._build_variant_bulk_input(
        variant_gid="gid://shopify/ProductVariant/777", listed_price=Decimal("19.99"), cost=Decimal("6.50")
    )
    assert variant_with_cost == {
        "id": "gid://shopify/ProductVariant/777",
        "price": "19.99",
        "inventoryItem": {"cost": "6.50"},
    }


@pytest.mark.asyncio
async def test_create_product_sets_real_taxonomy_category_and_product_type(monkeypatch):
    """
    User's explicit ask: auto-choose category and product type instead
    of leaving Shopify's "Choose a product category" empty (found live
    this session). Real Shopify Standard Product Taxonomy id for HOME,
    confirmed via live `taxonomy.categories` introspection, not guessed.
    """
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Ceramic Plant Pot",
        bullet_points=["Handmade"],
        seo_search_terms=["x"],
        listed_price=Decimal("19.99"),
        category=ProductCategory.HOME,
    )

    create_variables = calls[0]["variables"]
    assert create_variables["input"]["productType"] == "Home & Garden"
    assert create_variables["input"]["category"] == "gid://shopify/TaxonomyCategory/hg"


@pytest.mark.asyncio
async def test_create_product_other_category_gets_product_type_but_no_taxonomy_id(monkeypatch):
    """OTHER has no clean real taxonomy match -- productType still gets a real label, category stays correctly unset rather than guessed."""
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Mystery Gadget",
        bullet_points=["a"],
        seo_search_terms=["x"],
        listed_price=Decimal("9.99"),
        category=ProductCategory.OTHER,
    )

    create_variables = calls[0]["variables"]
    assert create_variables["input"]["productType"] == "General"
    assert "category" not in create_variables["input"]


@pytest.mark.asyncio
async def test_create_product_without_category_omits_both_fields(monkeypatch):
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Plain Widget", bullet_points=["a"], seo_search_terms=["x"], listed_price=Decimal("9.99")
    )

    create_variables = calls[0]["variables"]
    assert "productType" not in create_variables["input"]
    assert "category" not in create_variables["input"]


@pytest.mark.asyncio
async def test_create_product_sets_seo_body_html_and_files(monkeypatch):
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}},
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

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
    # Paired by index with image_urls -- the second image has no matching
    # alt-text entry (image_alt_texts is shorter), so it gets none, not
    # an IndexError or a reused/wrong alt text.
    assert create_variables["input"]["files"] == [
        {
            "originalSource": "https://cdn.example.com/a.jpg",
            "contentType": "IMAGE",
            "alt": "Front view of charging pad",
        },
        {"originalSource": "https://cdn.example.com/b.jpg", "contentType": "IMAGE"},
    ]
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
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/1",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/1"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if len(calls) == 2:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if len(calls) == 3:
            return _publications_response()
        return _publishable_publish_response()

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
        if "productVariantsBulkUpdate" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}
            )
        if "publications" in body["query"]:
            return _publications_response()
        assert "publishablePublish" in body["query"]
        return _publishable_publish_response()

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

    # productUpdate, productDefaultVariant, productVariantsBulkUpdate,
    # publications, publishablePublish -- never productImages/altText
    assert len(calls) == 5
    assert not any("productImages" in c["query"] or "productUpdateImageAltText" in c["query"] for c in calls)

    update_call = next(c for c in calls if "productUpdate(" in c["query"] and "seo" in c["variables"]["input"])
    assert update_call["variables"]["input"]["seo"]["title"] == "Widget - Great Value"
    assert "Frequently Asked Questions" in update_call["variables"]["input"]["descriptionHtml"]


@pytest.mark.asyncio
async def test_attach_model_3d_preserves_existing_media_by_id(monkeypatch):
    """
    3D Model Generation Engine: `productSet`'s `files` is a list field --
    confirmed live this session that omitting an existing media entry
    deletes it, not leaves it alone. attach_model_3d must re-fetch the
    product's current media and re-reference each by `id` alongside the
    new MODEL_3D file, or a real product's existing photos would vanish
    the moment a 3D model is attached.
    """
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productMedia" in body["query"] and len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "product": {
                            "media": {
                                "nodes": [
                                    {"id": "gid://shopify/MediaImage/1", "status": "READY"},
                                    {"id": "gid://shopify/MediaImage/2", "status": "READY"},
                                ]
                            }
                        }
                    }
                },
            )
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        # Second productMedia query, after the attach -- confirms nothing dropped.
        return httpx.Response(
            200,
            json={
                "data": {
                    "product": {
                        "media": {
                            "nodes": [
                                {"id": "gid://shopify/MediaImage/1", "status": "READY"},
                                {"id": "gid://shopify/MediaImage/2", "status": "READY"},
                                {"id": "gid://shopify/MediaImage/3", "status": "READY"},
                            ]
                        }
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    returned_url = await _publisher().attach_model_3d(
        shopify_product_id="123",
        model_url="https://3d.example.com/outputs/sf3d-abc.glb",
        alt_text="Ceramic Plant Pot",
    )
    assert returned_url == "https://3d.example.com/outputs/sf3d-abc.glb"

    assert len(calls) == 3
    productset_call = calls[1]
    files_input = productset_call["variables"]["input"]["files"]
    assert {"id": "gid://shopify/MediaImage/1"} in files_input
    assert {"id": "gid://shopify/MediaImage/2"} in files_input
    new_file = next(f for f in files_input if "originalSource" in f)
    assert new_file == {
        "originalSource": "https://3d.example.com/outputs/sf3d-abc.glb",
        "contentType": "MODEL_3D",
        "alt": "Ceramic Plant Pot",
    }
    assert productset_call["variables"]["identifier"] == {"id": "gid://shopify/Product/123"}


@pytest.mark.asyncio
async def test_attach_model_3d_raises_on_media_count_drop(monkeypatch):
    """
    Safety net: if the post-attach media count ever comes back lower than
    before the call (a regression in the merge-by-id logic, or an
    unexpected Shopify-side behavior change), this must raise loudly
    rather than silently report success while a live product's photos
    vanished.
    """
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productMedia" in body["query"] and len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "product": {
                            "media": {
                                "nodes": [
                                    {"id": "gid://shopify/MediaImage/1", "status": "READY"},
                                    {"id": "gid://shopify/MediaImage/2", "status": "READY"},
                                ]
                            }
                        }
                    }
                },
            )
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        # Simulates media having dropped after the call -- must be treated as a failure.
        return httpx.Response(
            200, json={"data": {"product": {"media": {"nodes": [{"id": "gid://shopify/MediaImage/1", "status": "READY"}]}}}}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="media count dropped"):
        await _publisher().attach_model_3d(
            shopify_product_id="123",
            model_url="https://3d.example.com/outputs/sf3d-abc.glb",
            alt_text="Ceramic Plant Pot",
        )


@pytest.mark.asyncio
async def test_attach_model_3d_raises_on_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        if "productMedia" in body["query"]:
            return httpx.Response(200, json={"data": {"product": {"media": {"nodes": []}}}})
        return httpx.Response(
            200,
            json={"data": {"productSet": {"product": None, "userErrors": [{"field": ["files"], "message": "bad file"}]}}},
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="userErrors"):
        await _publisher().attach_model_3d(
            shopify_product_id="123", model_url="https://3d.example.com/x.glb", alt_text="Widget"
        )


@pytest.mark.asyncio
async def test_attach_model_3d_requires_exactly_one_of_url_or_bytes():
    publisher = _publisher()
    with pytest.raises(ShopifyAdminError, match="exactly one"):
        await publisher.attach_model_3d(shopify_product_id="123", alt_text="Widget")
    with pytest.raises(ShopifyAdminError, match="exactly one"):
        await publisher.attach_model_3d(
            shopify_product_id="123",
            alt_text="Widget",
            model_url="https://3d.example.com/x.glb",
            model_bytes=b"fake",
        )


@pytest.mark.asyncio
async def test_attach_model_3d_with_bytes_uses_staged_upload_flow(monkeypatch):
    """
    HuggingFaceSpaceThreeDProvider's in-process output (gradio_client
    downloads the GLB to a local file, no URL of its own) -- same real
    two-step Shopify upload flow attach_product_video uses for
    `resource: VIDEO`, here with `resource: MODEL_3D` (confirmed via the
    same live schema introspection this session that found both real
    enum values on StagedUploadTargetGenerateUploadResource).
    """
    import json

    calls = []
    staged_upload_post = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://upload.example.com/staged-model":
            staged_upload_post["request"] = request
            return httpx.Response(200, text="")

        body = json.loads(request.read())
        calls.append(body)
        if "stagedUploadsCreate" in body["query"]:
            assert body["variables"]["input"][0]["resource"] == "MODEL_3D"
            assert body["variables"]["input"][0]["mimeType"] == "model/gltf-binary"
            assert body["variables"]["input"][0]["fileSize"] == str(len(b"fake-glb-bytes"))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "stagedUploadsCreate": {
                            "stagedTargets": [
                                {
                                    "url": "https://upload.example.com/staged-model",
                                    "resourceUrl": "https://cdn.shopify.com/staged/resource-model.glb",
                                    "parameters": [{"name": "key", "value": "abc"}],
                                }
                            ],
                            "userErrors": [],
                        }
                    }
                },
            )
        if "productMedia" in body["query"] and len([c for c in calls if "productMedia" in c["query"]]) == 1:
            return httpx.Response(200, json={"data": {"product": {"media": {"nodes": []}}}})
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        return httpx.Response(
            200, json={"data": {"product": {"media": {"nodes": [{"id": "gid://shopify/Model3d/1", "status": "READY"}]}}}}
        )

    _install_transport(monkeypatch, handler)
    returned_url = await _publisher().attach_model_3d(
        shopify_product_id="123", alt_text="Widget 3D model", model_bytes=b"fake-glb-bytes"
    )

    assert returned_url == "https://cdn.shopify.com/staged/resource-model.glb"
    upload_request = staged_upload_post["request"]
    assert b"fake-glb-bytes" in upload_request.content

    productset_call = next(c for c in calls if "productSet" in c["query"])
    new_file = next(f for f in productset_call["variables"]["input"]["files"] if "originalSource" in f)
    assert new_file["originalSource"] == "https://cdn.shopify.com/staged/resource-model.glb"
    assert new_file["contentType"] == "MODEL_3D"


@pytest.mark.asyncio
async def test_attach_product_video_preserves_existing_media_by_id_and_uses_video_content_type(monkeypatch):
    """
    Video Generation Engine: same merge-preserve-by-id mechanism as
    attach_model_3d (shared via _attach_file_preserving_existing_media),
    verified separately here for the distinct real Shopify contentType
    (`VIDEO`, not `MODEL_3D`) attach_product_video actually sends.
    """
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productMedia" in body["query"] and len(calls) == 1:
            return httpx.Response(
                200,
                json={"data": {"product": {"media": {"nodes": [{"id": "gid://shopify/MediaImage/1", "status": "READY"}]}}}},
            )
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "product": {
                        "media": {
                            "nodes": [
                                {"id": "gid://shopify/MediaImage/1", "status": "READY"},
                                {"id": "gid://shopify/Video/1", "status": "READY"},
                            ]
                        }
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    returned_url = await _publisher().attach_product_video(
        shopify_product_id="123",
        video_url="https://video.example.com/outputs/i2v-abc.mp4",
        alt_text="Ceramic Plant Pot showcase video",
    )
    assert returned_url == "https://video.example.com/outputs/i2v-abc.mp4"

    assert len(calls) == 3
    productset_call = calls[1]
    files_input = productset_call["variables"]["input"]["files"]
    assert {"id": "gid://shopify/MediaImage/1"} in files_input
    new_file = next(f for f in files_input if "originalSource" in f)
    assert new_file == {
        "originalSource": "https://video.example.com/outputs/i2v-abc.mp4",
        "contentType": "VIDEO",
        "alt": "Ceramic Plant Pot showcase video",
    }


@pytest.mark.asyncio
async def test_attach_product_video_raises_on_media_count_drop(monkeypatch):
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productMedia" in body["query"] and len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "product": {
                            "media": {
                                "nodes": [
                                    {"id": "gid://shopify/MediaImage/1", "status": "READY"},
                                    {"id": "gid://shopify/MediaImage/2", "status": "READY"},
                                ]
                            }
                        }
                    }
                },
            )
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        return httpx.Response(
            200, json={"data": {"product": {"media": {"nodes": [{"id": "gid://shopify/MediaImage/1", "status": "READY"}]}}}}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="attach_product_video: media count dropped"):
        await _publisher().attach_product_video(
            shopify_product_id="123",
            video_url="https://video.example.com/outputs/i2v-abc.mp4",
            alt_text="Ceramic Plant Pot showcase video",
        )


@pytest.mark.asyncio
async def test_attach_product_video_raises_on_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        if "productMedia" in body["query"]:
            return httpx.Response(200, json={"data": {"product": {"media": {"nodes": []}}}})
        return httpx.Response(
            200,
            json={"data": {"productSet": {"product": None, "userErrors": [{"field": ["files"], "message": "bad file"}]}}},
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="userErrors"):
        await _publisher().attach_product_video(
            shopify_product_id="123", video_url="https://video.example.com/x.mp4", alt_text="Widget"
        )


@pytest.mark.asyncio
async def test_attach_product_video_requires_exactly_one_of_url_or_bytes():
    publisher = _publisher()
    with pytest.raises(ShopifyAdminError, match="exactly one"):
        await publisher.attach_product_video(shopify_product_id="123", alt_text="Widget")
    with pytest.raises(ShopifyAdminError, match="exactly one"):
        await publisher.attach_product_video(
            shopify_product_id="123",
            alt_text="Widget",
            video_url="https://video.example.com/x.mp4",
            video_bytes=b"fake",
        )


@pytest.mark.asyncio
async def test_attach_product_video_with_bytes_uses_staged_upload_flow(monkeypatch):
    """
    SlideshowVideoProvider's in-process output (raw bytes, no URL of its
    own) -- real, documented Shopify two-step upload flow (confirmed via
    live schema/end-to-end testing this session): stagedUploadsCreate
    first (resource=VIDEO), then a direct POST to the returned presigned
    `url` with its `parameters` as form fields ahead of the file field,
    then the returned `resourceUrl` is what actually gets used as
    `originalSource` in the productSet call -- and returned to the caller.
    """
    import json

    calls = []
    staged_upload_post = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://upload.example.com/staged":
            staged_upload_post["request"] = request
            return httpx.Response(200, text="")

        body = json.loads(request.read())
        calls.append(body)
        if "stagedUploadsCreate" in body["query"]:
            assert body["variables"]["input"][0]["resource"] == "VIDEO"
            assert body["variables"]["input"][0]["mimeType"] == "video/mp4"
            assert body["variables"]["input"][0]["fileSize"] == str(len(b"fake-mp4-bytes"))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "stagedUploadsCreate": {
                            "stagedTargets": [
                                {
                                    "url": "https://upload.example.com/staged",
                                    "resourceUrl": "https://cdn.shopify.com/staged/resource-abc.mp4",
                                    "parameters": [
                                        {"name": "key", "value": "abc"},
                                        {"name": "policy", "value": "xyz"},
                                    ],
                                }
                            ],
                            "userErrors": [],
                        }
                    }
                },
            )
        if "productMedia" in body["query"] and len([c for c in calls if "productMedia" in c["query"]]) == 1:
            return httpx.Response(200, json={"data": {"product": {"media": {"nodes": []}}}})
        if "productSet" in body["query"]:
            return httpx.Response(
                200, json={"data": {"productSet": {"product": {"id": "gid://shopify/Product/123"}, "userErrors": []}}}
            )
        return httpx.Response(
            200, json={"data": {"product": {"media": {"nodes": [{"id": "gid://shopify/Video/1"}]}}}}
        )

    _install_transport(monkeypatch, handler)
    returned_url = await _publisher().attach_product_video(
        shopify_product_id="123", alt_text="Widget showcase video", video_bytes=b"fake-mp4-bytes"
    )

    assert returned_url == "https://cdn.shopify.com/staged/resource-abc.mp4"
    upload_request = staged_upload_post["request"]
    upload_body = upload_request.content
    assert b"fake-mp4-bytes" in upload_body
    assert b"abc" in upload_body  # the "key" parameter value
    assert b"xyz" in upload_body  # the "policy" parameter value

    productset_call = next(c for c in calls if "productSet" in c["query"])
    new_file = next(f for f in productset_call["variables"]["input"]["files"] if "originalSource" in f)
    assert new_file["originalSource"] == "https://cdn.shopify.com/staged/resource-abc.mp4"
    assert new_file["contentType"] == "VIDEO"


@pytest.mark.asyncio
async def test_stage_upload_bytes_raises_on_staged_uploads_create_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        return httpx.Response(
            200,
            json={
                "data": {
                    "stagedUploadsCreate": {
                        "stagedTargets": [],
                        "userErrors": [{"field": ["resource"], "message": "invalid resource"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="stagedUploadsCreate userErrors"):
        await _publisher().attach_product_video(
            shopify_product_id="123", alt_text="Widget", video_bytes=b"fake-mp4-bytes"
        )


@pytest.mark.asyncio
async def test_stage_upload_bytes_raises_on_upload_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://upload.example.com/staged":
            return httpx.Response(400, text="bad upload")

        import json

        body = json.loads(request.read())
        return httpx.Response(
            200,
            json={
                "data": {
                    "stagedUploadsCreate": {
                        "stagedTargets": [
                            {
                                "url": "https://upload.example.com/staged",
                                "resourceUrl": "https://cdn.shopify.com/staged/resource-abc.mp4",
                                "parameters": [{"name": "key", "value": "abc"}],
                            }
                        ],
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="staged upload to .* failed"):
        await _publisher().attach_product_video(
            shopify_product_id="123", alt_text="Widget", video_bytes=b"fake-mp4-bytes"
        )


class TestBuildSourceUrlMetafield:
    def test_none_returns_none(self):
        assert _publisher()._build_source_url_metafield(None) is None

    def test_empty_string_returns_none(self):
        assert _publisher()._build_source_url_metafield("") is None

    def test_real_url_builds_real_metafield_input(self):
        result = _publisher()._build_source_url_metafield("https://www.aliexpress.com/item/123.html")
        assert result == [
            {
                "namespace": "custom",
                "key": "source_url",
                "value": "https://www.aliexpress.com/item/123.html",
                "type": "url",
            }
        ]


@pytest.mark.asyncio
async def test_get_fulfillable_location_id_picks_first_fulfilling_location(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "locations": {
                        "nodes": [
                            {"id": "gid://shopify/Location/1", "fulfillsOnlineOrders": False},
                            {"id": "gid://shopify/Location/2", "fulfillsOnlineOrders": True},
                            {"id": "gid://shopify/Location/3", "fulfillsOnlineOrders": True},
                        ]
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    async with httpx.AsyncClient() as client:
        location_id = await _publisher()._get_fulfillable_location_id(client)
    assert location_id == "gid://shopify/Location/2"


@pytest.mark.asyncio
async def test_get_fulfillable_location_id_raises_when_none_fulfill(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": {"locations": {"nodes": [{"id": "gid://shopify/Location/1", "fulfillsOnlineOrders": False}]}}}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="no location with fulfillsOnlineOrders"):
        async with httpx.AsyncClient() as client:
            await _publisher()._get_fulfillable_location_id(client)


@pytest.mark.asyncio
async def test_set_inventory_quantity_uses_existing_stocked_location(monkeypatch):
    """
    `inventorySetQuantities` only works at a location the item is
    already stocked at (confirmed live this session) -- when the item
    already has an inventory level, that real location is used, not a
    freshly-looked-up "any fulfillable location" (which could be wrong,
    also confirmed live this session).
    """
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        calls.append(body)
        if "inventoryItemLevels" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "inventoryItem": {
                            "inventoryLevels": {"nodes": [{"location": {"id": "gid://shopify/Location/99"}}]}
                        }
                    }
                },
            )
        assert "inventorySetQuantities" in body["query"]
        assert body["variables"]["input"]["quantities"][0]["locationId"] == "gid://shopify/Location/99"
        assert body["variables"]["input"]["quantities"][0]["quantity"] == 100
        return httpx.Response(200, json={"data": {"inventorySetQuantities": {"inventoryAdjustmentGroup": None, "userErrors": []}}})

    _install_transport(monkeypatch, handler)
    async with httpx.AsyncClient() as client:
        await _publisher()._set_inventory_quantity(
            client, inventory_item_gid="gid://shopify/InventoryItem/1", quantity=100
        )
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_set_inventory_quantity_falls_back_to_activate_when_never_stocked(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        calls.append(body)
        if "inventoryItemLevels" in body["query"]:
            return httpx.Response(200, json={"data": {"inventoryItem": {"inventoryLevels": {"nodes": []}}}})
        if "locations" in body["query"]:
            return httpx.Response(
                200, json={"data": {"locations": {"nodes": [{"id": "gid://shopify/Location/5", "fulfillsOnlineOrders": True}]}}}
            )
        assert "inventoryActivate" in body["query"]
        assert body["variables"]["locationId"] == "gid://shopify/Location/5"
        assert body["variables"]["available"] == 50
        return httpx.Response(200, json={"data": {"inventoryActivate": {"inventoryLevel": {"id": "x"}, "userErrors": []}}})

    _install_transport(monkeypatch, handler)
    async with httpx.AsyncClient() as client:
        await _publisher()._set_inventory_quantity(
            client, inventory_item_gid="gid://shopify/InventoryItem/1", quantity=50
        )
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_set_inventory_quantity_raises_on_set_quantities_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.read())
        if "inventoryItemLevels" in body["query"]:
            return httpx.Response(
                200,
                json={"data": {"inventoryItem": {"inventoryLevels": {"nodes": [{"location": {"id": "gid://shopify/Location/99"}}]}}}},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "inventorySetQuantities": {
                        "inventoryAdjustmentGroup": None,
                        "userErrors": [{"field": ["input"], "message": "not stocked", "code": "ITEM_NOT_STOCKED_AT_LOCATION"}],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="inventorySetQuantities userErrors"):
        async with httpx.AsyncClient() as client:
            await _publisher()._set_inventory_quantity(
                client, inventory_item_gid="gid://shopify/InventoryItem/1", quantity=100
            )


@pytest.mark.asyncio
async def test_create_product_sets_inventory_quantity_and_source_url_metafield(monkeypatch):
    """
    End-to-end: create_product with both inventory_quantity and
    source_url given wires through to a real inventorySetQuantities call
    and a real metafields entry on the productSet input.
    """
    import json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        calls.append(body)
        if "productSet" in body["query"]:
            assert body["variables"]["input"]["metafields"] == [
                {"namespace": "custom", "key": "source_url", "value": "https://www.aliexpress.com/item/123.html", "type": "url"}
            ]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productSet": {
                            "product": {
                                "id": "gid://shopify/Product/555",
                                "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/777"}]},
                            },
                            "userErrors": [],
                        }
                    }
                },
            )
        if "productVariantsBulkUpdate" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "productVariantsBulkUpdate": {
                            "productVariants": [
                                {
                                    "id": "gid://shopify/ProductVariant/777",
                                    "price": "19.99",
                                    "inventoryItem": {"id": "gid://shopify/InventoryItem/42"},
                                }
                            ],
                            "userErrors": [],
                        }
                    }
                },
            )
        if "inventoryItemLevels" in body["query"]:
            return httpx.Response(200, json={"data": {"inventoryItem": {"inventoryLevels": {"nodes": []}}}})
        if "locations" in body["query"]:
            return httpx.Response(
                200, json={"data": {"locations": {"nodes": [{"id": "gid://shopify/Location/5", "fulfillsOnlineOrders": True}]}}}
            )
        if "inventoryActivate" in body["query"]:
            assert body["variables"]["available"] == 25
            return httpx.Response(200, json={"data": {"inventoryActivate": {"inventoryLevel": {"id": "x"}, "userErrors": []}}})
        if "publications" in body["query"]:
            return _publications_response()
        return _publishable_publish_response()

    _install_transport(monkeypatch, handler)
    await _publisher().create_product(
        title="Wireless Charging Pad",
        bullet_points=["Fast charging"],
        seo_search_terms=["wireless charger"],
        listed_price=Decimal("19.99"),
        inventory_quantity=25,
        source_url="https://www.aliexpress.com/item/123.html",
    )

    assert any("inventoryActivate" in c["query"] for c in calls)


class TestSlugify:
    def test_lowercases_and_hyphenates(self):
        assert _publisher()._slugify("Dark Brown") == "dark-brown"

    def test_collapses_extra_whitespace(self):
        assert _publisher()._slugify("  Deep   Navy Blue ") == "deep-navy-blue"


def _taxonomy_values_response(*, colors: dict[str, str], patterns: dict[str, str]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": {
                "node": {
                    "attributes": {
                        "nodes": [
                            {
                                "__typename": "TaxonomyChoiceListAttribute",
                                "name": "Color",
                                "values": {"nodes": [{"id": gid, "name": name} for name, gid in colors.items()]},
                            },
                            {
                                "__typename": "TaxonomyChoiceListAttribute",
                                "name": "Pattern",
                                "values": {"nodes": [{"id": gid, "name": name} for name, gid in patterns.items()]},
                            },
                            {"__typename": "TaxonomyMeasurementAttribute", "name": "Weight"},
                        ]
                    }
                }
            }
        },
    )


@pytest.mark.asyncio
async def test_fetch_taxonomy_choice_values_skips_non_choice_list_attributes(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return _taxonomy_values_response(
            colors={"Black": "gid://shopify/TaxonomyValue/1"}, patterns={"Solid": "gid://shopify/TaxonomyValue/2874"}
        )

    _install_transport(monkeypatch, handler)
    async with httpx.AsyncClient() as client:
        result = await _publisher()._fetch_taxonomy_choice_values(client)

    assert result == {
        "Color": {"black": "gid://shopify/TaxonomyValue/1"},
        "Pattern": {"solid": "gid://shopify/TaxonomyValue/2874"},
    }
    assert "Weight" not in result


@pytest.mark.asyncio
async def test_get_or_create_color_pattern_metaobject_reuses_existing_by_handle(monkeypatch):
    import json as json_module

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json_module.loads(request.read())
        calls.append(body)
        assert "metaobjectByHandle" in body["query"]
        return httpx.Response(
            200, json={"data": {"metaobjectByHandle": {"id": "gid://shopify/Metaobject/999"}}}
        )

    _install_transport(monkeypatch, handler)
    taxonomy_values = {
        "Color": {"black": "gid://shopify/TaxonomyValue/1"},
        "Pattern": {"solid": "gid://shopify/TaxonomyValue/2874"},
    }
    async with httpx.AsyncClient() as client:
        gid = await _publisher()._get_or_create_color_pattern_metaobject(
            client, color_name="Black", pattern_name=None, taxonomy_values=taxonomy_values
        )

    assert gid == "gid://shopify/Metaobject/999"
    assert len(calls) == 1  # never called metaobjectCreate


@pytest.mark.asyncio
async def test_get_or_create_color_pattern_metaobject_creates_when_missing(monkeypatch):
    import json as json_module

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json_module.loads(request.read())
        calls.append(body)
        if "metaobjectByHandle" in body["query"]:
            return httpx.Response(200, json={"data": {"metaobjectByHandle": None}})
        assert "metaobjectCreate" in body["query"]
        return httpx.Response(
            200,
            json={
                "data": {
                    "metaobjectCreate": {
                        "metaobject": {"id": "gid://shopify/Metaobject/1001", "handle": "black-solid"},
                        "userErrors": [],
                    }
                }
            },
        )

    _install_transport(monkeypatch, handler)
    taxonomy_values = {
        "Color": {"black": "gid://shopify/TaxonomyValue/1"},
        "Pattern": {"solid": "gid://shopify/TaxonomyValue/2874"},
    }
    async with httpx.AsyncClient() as client:
        gid = await _publisher()._get_or_create_color_pattern_metaobject(
            client, color_name="Black", pattern_name=None, taxonomy_values=taxonomy_values
        )

    assert gid == "gid://shopify/Metaobject/1001"
    create_call = calls[1]
    fields = {f["key"]: f["value"] for f in create_call["variables"]["metaobject"]["fields"]}
    assert fields["color_taxonomy_reference"] == json_module.dumps(["gid://shopify/TaxonomyValue/1"])
    assert fields["pattern_taxonomy_reference"] == "gid://shopify/TaxonomyValue/2874"
    assert fields["label"] == "Black"  # Solid pattern -> label is just the color name
    assert create_call["variables"]["metaobject"]["handle"] == "black-solid"


@pytest.mark.asyncio
async def test_get_or_create_color_pattern_metaobject_unmatched_color_returns_none(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never call Shopify once the color fails to match any real taxonomy value")

    _install_transport(monkeypatch, handler)
    taxonomy_values = {"Color": {"black": "gid://shopify/TaxonomyValue/1"}, "Pattern": {"solid": "gid://shopify/TaxonomyValue/2874"}}
    async with httpx.AsyncClient() as client:
        gid = await _publisher()._get_or_create_color_pattern_metaobject(
            client, color_name="Mauve Chartreuse", pattern_name=None, taxonomy_values=taxonomy_values
        )
    assert gid is None


@pytest.mark.asyncio
async def test_get_or_create_color_pattern_metaobject_unmatched_pattern_falls_back_to_solid(monkeypatch):
    import json as json_module

    def handler(request: httpx.Request) -> httpx.Response:
        body = json_module.loads(request.read())
        if "metaobjectByHandle" in body["query"]:
            # Must have resolved the unmatched "Paisley" down to "Solid" before building the handle.
            assert body["variables"]["handle"]["handle"] == "black-solid"
            return httpx.Response(200, json={"data": {"metaobjectByHandle": {"id": "gid://shopify/Metaobject/1"}}})
        raise AssertionError("should not reach metaobjectCreate in this test")

    _install_transport(monkeypatch, handler)
    taxonomy_values = {"Color": {"black": "gid://shopify/TaxonomyValue/1"}, "Pattern": {"solid": "gid://shopify/TaxonomyValue/2874"}}
    async with httpx.AsyncClient() as client:
        gid = await _publisher()._get_or_create_color_pattern_metaobject(
            client, color_name="Black", pattern_name="Paisley (not real)", taxonomy_values=taxonomy_values
        )
    assert gid == "gid://shopify/Metaobject/1"


@pytest.mark.asyncio
async def test_attach_metafields_preserving_existing_merges_and_excludes_global(monkeypatch):
    import json as json_module

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json_module.loads(request.read())
        calls.append(body)
        if "productMetafields" in body["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "product": {
                            "metafields": {
                                "nodes": [
                                    {"namespace": "global", "key": "title_tag", "value": "x", "type": "string"},
                                    {
                                        "namespace": "custom",
                                        "key": "source_url",
                                        "value": "https://example.com/item/1",
                                        "type": "url",
                                    },
                                ]
                            }
                        }
                    }
                },
            )
        assert "productSet" in body["query"]
        return httpx.Response(200, json={"data": {"productSet": {"userErrors": []}}})

    _install_transport(monkeypatch, handler)
    async with httpx.AsyncClient() as client:
        await _publisher()._attach_metafields_preserving_existing(
            client,
            shopify_product_id="123",
            new_metafields=[{"namespace": "custom", "key": "material", "value": "Bamboo", "type": "single_line_text_field"}],
        )

    productset_call = calls[1]
    submitted = productset_call["variables"]["input"]["metafields"]
    keys = {(m["namespace"], m["key"]) for m in submitted}
    assert ("global", "title_tag") not in keys  # excluded, would 'Key must be unique' error
    assert ("custom", "source_url") in keys  # preserved from existing
    assert ("custom", "material") in keys  # newly added
    assert productset_call["variables"]["identifier"] == {"id": "gid://shopify/Product/123"}


@pytest.mark.asyncio
async def test_attach_metafields_preserving_existing_raises_on_user_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json as json_module

        body = json_module.loads(request.read())
        if "productMetafields" in body["query"]:
            return httpx.Response(200, json={"data": {"product": {"metafields": {"nodes": []}}}})
        return httpx.Response(
            200, json={"data": {"productSet": {"userErrors": [{"field": ["metafields"], "message": "boom"}]}}}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(ShopifyAdminError, match="productSet"):
        async with httpx.AsyncClient() as client:
            await _publisher()._attach_metafields_preserving_existing(
                client, shopify_product_id="123", new_metafields=[]
            )


@pytest.mark.asyncio
async def test_attach_category_metafields_empty_values_filtered_out_and_no_calls_made(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not call Shopify when every given attribute value is empty/falsy")

    _install_transport(monkeypatch, handler)
    result = await _publisher().attach_category_metafields(
        shopify_product_id="123", attributes={"color": "", "material": ""}
    )
    assert result == {}


@pytest.mark.asyncio
async def test_attach_category_metafields_matched_color_uses_category_metafield(monkeypatch):
    import json as json_module

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json_module.loads(request.read())
        calls.append(body)
        query = body["query"]
        if "taxonomyAttributeValues" in query:
            return _taxonomy_values_response(
                colors={"Black": "gid://shopify/TaxonomyValue/1"}, patterns={"Solid": "gid://shopify/TaxonomyValue/2874"}
            )
        if "metaobjectByHandle" in query:
            return httpx.Response(200, json={"data": {"metaobjectByHandle": {"id": "gid://shopify/Metaobject/999"}}})
        if "productMetafields" in query:
            return httpx.Response(200, json={"data": {"product": {"metafields": {"nodes": []}}}})
        assert "productSet" in query
        return httpx.Response(200, json={"data": {"productSet": {"userErrors": []}}})

    _install_transport(monkeypatch, handler)
    write_paths = await _publisher().attach_category_metafields(
        shopify_product_id="123", attributes={"color": "Black", "material": "Bamboo Wood"}
    )

    assert write_paths == {"color": "category_metafield", "material": "custom_metafield"}
    productset_call = next(c for c in calls if "productSet" in c["query"])
    submitted = productset_call["variables"]["input"]["metafields"]
    color_metafield = next(m for m in submitted if m["key"] == "color-pattern")
    assert color_metafield["namespace"] == "shopify"
    assert color_metafield["type"] == "list.metaobject_reference"
    assert color_metafield["value"] == json_module.dumps(["gid://shopify/Metaobject/999"])
    material_metafield = next(m for m in submitted if m["key"] == "material")
    assert material_metafield == {
        "namespace": "custom",
        "key": "material",
        "value": "Bamboo Wood",
        "type": "single_line_text_field",
    }


@pytest.mark.asyncio
async def test_attach_category_metafields_unmatched_color_falls_back_to_custom(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json as json_module

        body = json_module.loads(request.read())
        query = body["query"]
        if "taxonomyAttributeValues" in query:
            return _taxonomy_values_response(
                colors={"Black": "gid://shopify/TaxonomyValue/1"}, patterns={"Solid": "gid://shopify/TaxonomyValue/2874"}
            )
        if "productMetafields" in query:
            return httpx.Response(200, json={"data": {"product": {"metafields": {"nodes": []}}}})
        assert "productSet" in query
        return httpx.Response(200, json={"data": {"productSet": {"userErrors": []}}})

    _install_transport(monkeypatch, handler)
    write_paths = await _publisher().attach_category_metafields(
        shopify_product_id="123", attributes={"color": "Mauve Chartreuse", "pattern": "Paisley"}
    )
    assert write_paths == {"color": "custom_metafield", "pattern": "custom_metafield"}


@pytest.mark.asyncio
async def test_attach_category_metafields_pattern_without_color_falls_back_to_custom(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        import json as json_module

        body = json_module.loads(request.read())
        query = body["query"]
        if "taxonomyAttributeValues" in query:
            raise AssertionError("pattern-only has no metaobject path -- must never fetch taxonomy values")
        if "productMetafields" in query:
            return httpx.Response(200, json={"data": {"product": {"metafields": {"nodes": []}}}})
        assert "productSet" in query
        return httpx.Response(200, json={"data": {"productSet": {"userErrors": []}}})

    _install_transport(monkeypatch, handler)
    write_paths = await _publisher().attach_category_metafields(
        shopify_product_id="123", attributes={"pattern": "Striped"}
    )
    assert write_paths == {"pattern": "custom_metafield"}
