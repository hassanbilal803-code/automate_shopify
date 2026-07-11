"""Tests app.integrations.trend_providers's HTTP-based clients (mocked transport) and the documented-blocked stubs."""
from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.core.config import Settings
from app.integrations.trend_providers import (
    A1688Client,
    AlibabaClient,
    AliExpressClient,
    AmazonBestSellersProvider,
    AmazonProductAdvertisingClient,
    CJdropshippingClient,
    EtsyClient,
    GoogleTrendsProvider,
    PinterestTrendsProvider,
    SupplierOrderError,
    SupplierOrderStatus,
    TemuClient,
    TikTokShopClient,
    TikTokTrendProvider,
    TrendProviderError,
    WebProductTrendResult,
    WebTrendSearchProvider,
    _sigv4_signing_key,
)


def _install_transport(monkeypatch, handler):
    import app.integrations.trend_providers as trend_providers_module

    original_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(trend_providers_module.httpx, "AsyncClient", _client_factory)


class TestCJdropshippingClient:
    def _client(self) -> CJdropshippingClient:
        return CJdropshippingClient(base_url="https://cj.example.com/api", api_key="test-key")

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/product/list"
            assert request.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "list": [
                            {
                                "productId": "CJ123",
                                "productNameEn": "Wireless Charger",
                                "sellPrice": "5.50",
                                "productImageSet": ["https://cdn.example.com/a.jpg"],
                                "shippingDays": 10,
                                "sales30Days": 240,
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover(limit=10)

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "CJ123"
        assert c.title == "Wireless Charger"
        assert c.raw_cost == Decimal("5.50")
        assert c.shipping_days == 10
        assert c.estimated_monthly_sales == 240

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"list": [{"productId": "CJ1"}]}})  # missing required fields

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert candidates == []

    @pytest.mark.asyncio
    async def test_4xx_raises_non_retryable_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="bad request")

        _install_transport(monkeypatch, handler)
        with pytest.raises(TrendProviderError, match="400"):
            await self._client().discover()

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            CJdropshippingClient(base_url="", api_key="")

    @pytest.mark.asyncio
    async def test_place_order_returns_supplier_order_id(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/shopping/order/createOrder"
            assert request.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(200, json={"data": {"orderId": "CJORD-1"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().place_order(
            source_product_id="CJ123",
            quantity=2,
            shipping_name="Jane Doe",
            shipping_address_line1="1 Main St",
            shipping_address_line2=None,
            shipping_city="Karachi",
            shipping_country_code="PK",
            shipping_postal_code=None,
            shipping_phone="+923001234567",
        )

        assert result.supplier_order_id == "CJORD-1"

    @pytest.mark.asyncio
    async def test_place_order_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {}})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().place_order(
                source_product_id="CJ123",
                quantity=1,
                shipping_name="Jane Doe",
                shipping_address_line1="1 Main St",
                shipping_address_line2=None,
                shipping_city="Karachi",
                shipping_country_code="PK",
                shipping_postal_code=None,
                shipping_phone="+923001234567",
            )

    @pytest.mark.asyncio
    async def test_get_order_status_maps_shipped_with_tracking(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/shopping/order/getOrderDetail"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "orderStatus": "Shipped",
                        "trackNumber": "TRACK123",
                        "logisticName": "CJPacket",
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("CJORD-1")

        assert result.status == SupplierOrderStatus.SHIPPED
        assert result.tracking_number == "TRACK123"
        assert result.tracking_carrier == "CJPacket"

    @pytest.mark.asyncio
    async def test_get_order_status_unknown_status_defaults_to_placed(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"orderStatus": "some_new_status"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("CJORD-1")

        assert result.status == SupplierOrderStatus.PLACED
        assert result.tracking_number is None

    @pytest.mark.asyncio
    async def test_get_order_status_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": None})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().get_order_status("CJORD-1")


class TestAliExpressClient:
    def _client(self) -> AliExpressClient:
        return AliExpressClient(base_url="https://ali.example.com/api", api_key="test-key")

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/affiliate/product/query"
            return httpx.Response(
                200,
                json={
                    "result": {
                        "products": [
                            {
                                "product_id": "ALI456",
                                "product_title": "Fast Charging Cable",
                                "target_sale_price": "3.20",
                                "target_sale_price_currency": "USD",
                                "product_main_image_url": "https://cdn.example.com/b.jpg",
                                "evaluate_rate": "4.6",
                                "lastest_volume": 900,
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "ALI456"
        assert c.raw_cost == Decimal("3.20")
        assert c.supplier_rating == Decimal("4.6")
        assert c.estimated_monthly_sales == 900

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {"products": [{"product_id": "ALI1"}]}})

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert candidates == []

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            AliExpressClient(base_url="", api_key="")

    @pytest.mark.asyncio
    async def test_place_order_returns_supplier_order_id(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/affiliate/order/create"
            assert request.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(200, json={"result": {"order_id": "ALIORD-1"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().place_order(
            source_product_id="ALI456",
            quantity=1,
            shipping_name="Jane Doe",
            shipping_address_line1="1 Main St",
            shipping_address_line2=None,
            shipping_city="Karachi",
            shipping_country_code="PK",
            shipping_postal_code=None,
            shipping_phone="+923001234567",
        )

        assert result.supplier_order_id == "ALIORD-1"

    @pytest.mark.asyncio
    async def test_place_order_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {}})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().place_order(
                source_product_id="ALI456",
                quantity=1,
                shipping_name="Jane Doe",
                shipping_address_line1="1 Main St",
                shipping_address_line2=None,
                shipping_city="Karachi",
                shipping_country_code="PK",
                shipping_postal_code=None,
                shipping_phone="+923001234567",
            )

    @pytest.mark.asyncio
    async def test_get_order_status_maps_shipped_with_tracking(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/affiliate/order/query"
            return httpx.Response(
                200,
                json={"result": {"order_status": "Shipped", "tracking_number": "TRACKALI1", "tracking_carrier": "AliExpress Standard Shipping"}},
            )

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("ALIORD-1")

        assert result.status == SupplierOrderStatus.SHIPPED
        assert result.tracking_number == "TRACKALI1"
        assert result.tracking_carrier == "AliExpress Standard Shipping"

    @pytest.mark.asyncio
    async def test_get_order_status_unknown_status_defaults_to_placed(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {"order_status": "some_new_status"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("ALIORD-1")

        assert result.status == SupplierOrderStatus.PLACED
        assert result.tracking_number is None

    @pytest.mark.asyncio
    async def test_get_order_status_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": None})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().get_order_status("ALIORD-1")


class TestTemuClient:
    def _client(self) -> TemuClient:
        return TemuClient(base_url="https://temu.example.com/api", api_key="test-key")

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/affiliate/product/search"
            assert request.headers["Authorization"] == "Bearer test-key"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "goodsList": [
                            {
                                "goodsId": "TEMU789",
                                "goodsName": "LED Desk Lamp",
                                "goodsDesc": "Adjustable brightness desk lamp",
                                "minGroupPrice": "6.50",
                                "currency": "USD",
                                "thumbUrl": "https://cdn.example.com/c.jpg",
                                "commentNum": 150,
                                "goodsScore": "4.4",
                                "salesTip": 300,
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "TEMU789"
        assert c.raw_cost == Decimal("6.50")
        assert c.review_count == 150
        assert c.review_avg_rating == Decimal("4.4")
        assert c.estimated_monthly_sales == 300

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"goodsList": [{"goodsId": "TEMU1"}]}})

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert candidates == []

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            TemuClient(base_url="", api_key="")


class TestEtsyClient:
    def _client(self) -> EtsyClient:
        return EtsyClient(base_url="https://openapi.etsy.com", api_key="test-keystring")

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates_and_uses_x_api_key_header(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v3/application/listings/active"
            # Etsy's real auth header is x-api-key, not Authorization: Bearer.
            assert request.headers["x-api-key"] == "test-keystring"
            assert "Authorization" not in request.headers
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "listing_id": 555,
                            "title": "Handmade Ceramic Mug",
                            "description": "A hand-thrown ceramic mug.",
                            "price": {"amount": 2500, "divisor": 100, "currency_code": "USD"},
                        }
                    ]
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "555"
        assert c.raw_cost == Decimal("25.00")
        assert c.currency == "USD"
        assert c.image_urls == []

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": [{"listing_id": 1}]})

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert candidates == []

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            EtsyClient(base_url="", api_key="")


class TestGoogleTrendsProvider:
    @pytest.mark.asyncio
    async def test_discover_returns_trending_terms_as_candidates(self, monkeypatch):
        import sys
        import types

        import pandas as pd

        fake_pytrends_module = types.ModuleType("pytrends")
        fake_request_module = types.ModuleType("pytrends.request")

        class _FakeTrendReq:
            def __init__(self, *a, **kw):
                pass

            def trending_searches(self, *, pn):
                return pd.DataFrame(["Wireless Earbuds", "Standing Desk", "Yoga Mat"])

        fake_request_module.TrendReq = _FakeTrendReq
        monkeypatch.setitem(sys.modules, "pytrends", fake_pytrends_module)
        monkeypatch.setitem(sys.modules, "pytrends.request", fake_request_module)

        candidates = await GoogleTrendsProvider().discover(limit=2)

        assert len(candidates) == 2
        assert candidates[0].title == "Wireless Earbuds"
        # Not self-prefixed -- the orchestration task adds "google_trends:" once.
        assert candidates[0].source_product_id == "Wireless Earbuds"
        assert candidates[0].raw_cost == Decimal("0")

    @pytest.mark.asyncio
    async def test_discover_raises_clear_error_if_pytrends_missing(self, monkeypatch):
        import sys

        monkeypatch.setitem(sys.modules, "pytrends", None)
        monkeypatch.setitem(sys.modules, "pytrends.request", None)

        with pytest.raises(TrendProviderError, match="not installed"):
            await GoogleTrendsProvider().discover()


class TestBlockedProviders:
    """
    These three must never silently return fake data -- no legitimate
    public API exists for any of them (see the module docstring), so
    `discover()` must raise loudly rather than pretend to have real trend
    data.
    """

    @pytest.mark.asyncio
    async def test_tiktok_raises_with_clear_reason(self):
        with pytest.raises(TrendProviderError, match="ads-only"):
            await TikTokTrendProvider().discover()

    @pytest.mark.asyncio
    async def test_pinterest_raises_with_clear_reason(self):
        with pytest.raises(TrendProviderError, match="no public API"):
            await PinterestTrendsProvider().discover()

    @pytest.mark.asyncio
    async def test_amazon_best_sellers_raises_with_clear_reason(self):
        with pytest.raises(TrendProviderError, match="ToS"):
            await AmazonBestSellersProvider().discover()


class _FakeRedis:
    def __init__(self):
        self._store: dict[str, str] = {}

    async def get(self, key):
        return self._store.get(key)

    async def incrbyfloat(self, key, amount):
        current = float(self._store.get(key, "0"))
        new_value = current + amount
        self._store[key] = str(new_value)
        return new_value

    async def expire(self, key, ttl):
        pass


class _FakeMessages:
    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc

    async def create(self, **kwargs):
        if self._exc is not None:
            raise self._exc
        return self._response


class _FakeAsyncAnthropic:
    def __init__(self, response=None, exc=None, **kwargs):
        self.messages = _FakeMessages(response=response, exc=exc)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        ANTHROPIC_API_KEY="test-key",
        CLAUDE_DAILY_SPEND_CAP_USD=25.0,
        CLAUDE_INPUT_PRICE_PER_MTOK_USD=3.0,
        CLAUDE_OUTPUT_PRICE_PER_MTOK_USD=15.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _text_response(json_text: str, *, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json_text)],
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=500, output_tokens=200),
    )


class TestWebTrendSearchProvider:
    def test_missing_api_key_raises_at_construction(self):
        with pytest.raises(TrendProviderError, match="not configured"):
            WebTrendSearchProvider(settings=_settings(ANTHROPIC_API_KEY=None), redis_client=_FakeRedis())

    @pytest.mark.asyncio
    async def test_discover_happy_path_parses_candidates(self, monkeypatch):
        import hashlib

        result = WebProductTrendResult(
            candidates=[
                {
                    "title": "Portable Blender",
                    "description": "A compact USB-rechargeable blender.",
                    "category_hint": "home",
                    "estimated_price_usd": 25.0,
                    "source_url": "https://example.com/trending-gadgets",
                    "why_trending": "Featured in a viral 'best gadgets of 2026' roundup.",
                }
            ]
        )
        response = _text_response(result.model_dump_json())
        fake_client = _FakeAsyncAnthropic(response=response)
        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", lambda **kw: fake_client)

        provider = WebTrendSearchProvider(settings=_settings(), redis_client=_FakeRedis())
        candidates = await provider.discover(limit=10)

        assert len(candidates) == 1
        candidate = candidates[0]
        assert candidate.title == "Portable Blender"
        assert candidate.raw_cost == Decimal("25.0")
        assert candidate.currency == "USD"
        assert "viral" in candidate.description
        assert candidate.image_urls == []
        assert candidate.supplier_rating is None
        # Stable hash-based id, not self-prefixed with the provider name
        # (the orchestration task adds "web_trend_search:" once).
        assert candidate.source_product_id == hashlib.sha256(b"https://example.com/trending-gadgets").hexdigest()[:16]

    @pytest.mark.asyncio
    async def test_no_price_mentioned_defaults_raw_cost_to_zero(self, monkeypatch):
        result = WebProductTrendResult(
            candidates=[
                {
                    "title": "Mystery Gadget",
                    "description": "Some gadget.",
                    "category_hint": None,
                    "estimated_price_usd": None,
                    "source_url": "https://example.com/x",
                    "why_trending": "Trending on social media.",
                }
            ]
        )
        response = _text_response(result.model_dump_json())
        fake_client = _FakeAsyncAnthropic(response=response)
        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", lambda **kw: fake_client)

        provider = WebTrendSearchProvider(settings=_settings(), redis_client=_FakeRedis())
        candidates = await provider.discover()

        assert candidates[0].raw_cost == Decimal("0")
        assert candidates[0].category_hint is None

    @pytest.mark.asyncio
    async def test_refusal_raises(self, monkeypatch):
        response = _text_response("{}", stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
        fake_client = _FakeAsyncAnthropic(response=response)
        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", lambda **kw: fake_client)

        provider = WebTrendSearchProvider(settings=_settings(), redis_client=_FakeRedis())
        with pytest.raises(TrendProviderError, match="refused"):
            await provider.discover()

    @pytest.mark.asyncio
    async def test_malformed_json_raises(self, monkeypatch):
        response = _text_response("not valid json")
        fake_client = _FakeAsyncAnthropic(response=response)
        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", lambda **kw: fake_client)

        provider = WebTrendSearchProvider(settings=_settings(), redis_client=_FakeRedis())
        with pytest.raises(TrendProviderError, match="malformed"):
            await provider.discover()

    @pytest.mark.asyncio
    async def test_spend_cap_exceeded_short_circuits_before_calling_claude(self, monkeypatch):
        from app.ai.spend_tracker import ClaudeSpendCapExceeded, record_spend

        def _boom(**kw):
            raise AssertionError("should not construct an Anthropic client once the spend cap is hit")

        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", _boom)

        redis_client = _FakeRedis()
        settings = _settings(CLAUDE_DAILY_SPEND_CAP_USD=1.0)
        await record_spend(redis_client, Decimal("1.0"))

        provider = WebTrendSearchProvider(settings=settings, redis_client=redis_client)
        with pytest.raises(ClaudeSpendCapExceeded):
            await provider.discover()

    @pytest.mark.asyncio
    async def test_category_kwarg_wins_over_claudes_own_category_hint(self, monkeypatch):
        from app.schemas.enrichment import ProductCategory

        result = WebProductTrendResult(
            candidates=[
                {
                    "title": "Yoga Mat",
                    "description": "Eco-friendly yoga mat.",
                    "category_hint": "electronics",  # deliberately wrong -- the category kwarg should win
                    "estimated_price_usd": 15.0,
                    "source_url": "https://example.com/yoga",
                    "why_trending": "Trending in fitness roundups.",
                }
            ]
        )
        captured_kwargs = {}

        class _CapturingMessages:
            async def create(self, **kwargs):
                captured_kwargs.update(kwargs)
                return _text_response(result.model_dump_json())

        class _CapturingClient:
            def __init__(self, **kw):
                self.messages = _CapturingMessages()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

        monkeypatch.setattr("app.integrations.trend_providers.anthropic.AsyncAnthropic", lambda **kw: _CapturingClient())

        provider = WebTrendSearchProvider(settings=_settings(), redis_client=_FakeRedis())
        candidates = await provider.discover(category=ProductCategory.HOME)

        assert candidates[0].category_hint == ProductCategory.HOME
        assert "home" in captured_kwargs["messages"][0]["content"].lower()


class TestSigV4SigningKey:
    def test_matches_independently_computed_derivation(self):
        """
        Re-derives the same AWS SigV4 signing-key chain independently
        (date -> region -> service -> "aws4_request", each step a plain
        HMAC-SHA256) directly against stdlib hmac/hashlib, rather than
        asserting a specific memorized AWS documentation constant this
        environment has no way to verify live -- an earlier version of
        this test asserted a recalled hex string that turned out wrong
        (unverifiable from memory, not a real bug in the implementation
        it was checking), so this instead independently re-implements
        the spec-defined chain and compares. Still catches a real bug
        in the chain's *structure* (wrong step order, missing "AWS4"
        prefix, wrong final "aws4_request" literal) without depending
        on an external constant.
        """
        import hashlib as hashlib_module
        import hmac as hmac_module

        secret_key, date_stamp, region, service = "test-secret-key", "20260101", "us-west-2", "ProductAdvertisingAPI"

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac_module.new(key, msg.encode("utf-8"), hashlib_module.sha256).digest()

        k_date = _hmac(f"AWS4{secret_key}".encode("utf-8"), date_stamp)
        k_region = _hmac(k_date, region)
        k_service = _hmac(k_region, service)
        expected = _hmac(k_service, "aws4_request")

        assert _sigv4_signing_key(secret_key, date_stamp, region, service) == expected

    def test_different_inputs_produce_different_keys(self):
        base = _sigv4_signing_key("secret", "20260101", "us-east-1", "svc")
        assert base != _sigv4_signing_key("different-secret", "20260101", "us-east-1", "svc")
        assert base != _sigv4_signing_key("secret", "20260102", "us-east-1", "svc")
        assert len(base) == 32  # SHA256 digest length


class TestAmazonProductAdvertisingClient:
    def _client(self, **overrides) -> AmazonProductAdvertisingClient:
        defaults = dict(access_key="AKIATEST", secret_key="test-secret-key", partner_tag="mystore-20")
        defaults.update(overrides)
        return AmazonProductAdvertisingClient(**defaults)

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            AmazonProductAdvertisingClient(access_key="", secret_key="", partner_tag="")

    @pytest.mark.asyncio
    async def test_discover_sends_correctly_signed_request(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.read())
            return httpx.Response(200, json={"SearchResult": {"Items": []}})

        _install_transport(monkeypatch, handler)
        await self._client().discover(limit=3)

        assert captured["url"] == "https://webservices.amazon.com/paapi5/searchitems"
        assert captured["body"]["PartnerTag"] == "mystore-20"
        assert captured["body"]["PartnerType"] == "Associates"
        assert captured["body"]["ItemCount"] == 3

        auth = captured["headers"]["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIATEST/")
        assert "/us-east-1/ProductAdvertisingAPI/aws4_request" in auth
        assert "SignedHeaders=content-encoding;content-type;host;x-amz-date;x-amz-target" in auth
        signature = auth.rsplit("Signature=", 1)[1]
        assert len(signature) == 64
        int(signature, 16)  # valid hex

        assert captured["headers"]["x-amz-target"] == "com.amazon.paapi5.v1.ProductAdvertisingAPIv1.SearchItems"
        assert captured["headers"]["content-encoding"] == "amz-1.0"

    @pytest.mark.asyncio
    async def test_item_count_capped_at_ten(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.read())
            return httpx.Response(200, json={"SearchResult": {"Items": []}})

        _install_transport(monkeypatch, handler)
        await self._client().discover(limit=50)

        assert captured["body"]["ItemCount"] == 10

    @pytest.mark.asyncio
    async def test_different_secret_key_changes_signature(self, monkeypatch):
        captured_signatures = []

        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers["authorization"]
            captured_signatures.append(auth.rsplit("Signature=", 1)[1])
            return httpx.Response(200, json={"SearchResult": {"Items": []}})

        _install_transport(monkeypatch, handler)
        await self._client(secret_key="secret-one").discover()
        await self._client(secret_key="secret-two").discover()

        assert captured_signatures[0] != captured_signatures[1]

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "SearchResult": {
                        "Items": [
                            {
                                "ASIN": "B0EXAMPLE1",
                                "ItemInfo": {"Title": {"DisplayValue": "Portable Blender"}},
                                "Offers": {"Listings": [{"Price": {"Amount": 24.99}}]},
                                "Images": {"Primary": {"Medium": {"URL": "https://m.media-amazon.com/img.jpg"}}},
                                "CustomerReviews": {"Count": 320, "StarRating": {"Value": 4.5}},
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "B0EXAMPLE1"
        assert c.title == "Portable Blender"
        assert c.raw_cost == Decimal("24.99")
        assert c.image_urls == ["https://m.media-amazon.com/img.jpg"]
        assert c.review_count == 320
        assert c.review_avg_rating == Decimal("4.5")

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"SearchResult": {"Items": [{"ASIN": "B0BAD"}]}})

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert candidates == []

    @pytest.mark.asyncio
    async def test_4xx_raises_non_retryable_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="InvalidSignature")

        _install_transport(monkeypatch, handler)
        with pytest.raises(TrendProviderError, match="400"):
            await self._client().discover()


class TestTopProtocolSigning:
    def test_sign_matches_independently_computed_top_protocol_algorithm(self):
        """
        Re-derives the documented Taobao/Alibaba "TOP" signing algorithm
        (sort params, concatenate key+value with no separators, wrap the
        app secret around both sides, MD5, uppercase hex) independently
        in this test, rather than asserting a memorized external
        constant -- see TestSigV4SigningKey's docstring for why that's
        the more honest approach when no live reference is available.
        """
        client = AlibabaClient(base_url="https://api.alibaba.example.com/router", app_key="testkey", app_secret="testsecret")
        params = {
            "method": "test.method",
            "app_key": "testkey",
            "timestamp": "2026-01-01 00:00:00",
            "format": "json",
            "v": "2.0",
            "sign_method": "md5",
            "page_size": "10",
        }

        import hashlib as hashlib_module

        concatenated = "".join(f"{k}{v}" for k, v in sorted(params.items()))
        expected = hashlib_module.md5(f"testsecret{concatenated}testsecret".encode("utf-8")).hexdigest().upper()

        assert client._sign(params) == expected

    def test_different_secret_changes_signature(self):
        params = {"method": "x", "app_key": "k"}
        sig_a = AlibabaClient(base_url="https://a.example.com", app_key="k", app_secret="secret-a")._sign(params)
        sig_b = AlibabaClient(base_url="https://a.example.com", app_key="k", app_secret="secret-b")._sign(params)
        assert sig_a != sig_b


class TestAlibabaClient:
    def _client(self) -> AlibabaClient:
        return AlibabaClient(
            base_url="https://api.alibaba.example.com/router", app_key="test-app-key", app_secret="test-app-secret"
        )

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            AlibabaClient(base_url="", app_key="", app_secret="")

    @pytest.mark.asyncio
    async def test_discover_sends_signed_get_request(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"result": {"products": []}})

        _install_transport(monkeypatch, handler)
        await self._client().discover(limit=5)

        assert captured["params"]["method"] == "alibaba.icbu.product.search"
        assert captured["params"]["app_key"] == "test-app-key"
        assert captured["params"]["sign_method"] == "md5"
        assert captured["params"]["page_size"] == "5"
        assert len(captured["params"]["sign"]) == 32  # MD5 hex digest length
        int(captured["params"]["sign"], 16)  # valid hex

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "result": {
                        "products": [
                            {
                                "product_id": "ALIBABA123",
                                "subject": "Bulk Stainless Steel Water Bottles",
                                "price": "3.50",
                                "currency": "USD",
                                "image_url": "https://cdn.example.com/bottle.jpg",
                                "supplier_score": "4.8",
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "ALIBABA123"
        assert c.raw_cost == Decimal("3.50")
        assert c.supplier_rating == Decimal("4.8")

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {"products": [{"product_id": "X"}]}})

        _install_transport(monkeypatch, handler)
        assert await self._client().discover() == []


class TestA1688Client:
    def _client(self, **overrides) -> A1688Client:
        defaults = dict(
            base_url="https://api.1688.example.com/router",
            app_key="test-app-key",
            app_secret="test-app-secret",
            cny_to_usd_rate=Decimal("0.14"),
        )
        defaults.update(overrides)
        return A1688Client(**defaults)

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            A1688Client(base_url="", app_key="", app_secret="", cny_to_usd_rate=Decimal("0.14"))

    @pytest.mark.asyncio
    async def test_discover_converts_cny_price_to_usd(self, monkeypatch):
        """The real, most important behavior of this client: CNY must never pass through unconverted as if it were USD."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "result": {
                        "data": [
                            {
                                "offerId": "OFFER1688",
                                "subject": "Wireless Earbuds Bulk Pack",
                                "price": "100.00",  # CNY
                                "imageUrl": "https://cdn.example.com/earbuds.jpg",
                                "monthSold": 500,
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client(cny_to_usd_rate=Decimal("0.14")).discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "OFFER1688"
        # 100 CNY * 0.14 = 14.00 USD -- not 100.00 treated as if it were already USD.
        assert c.raw_cost == Decimal("14.00")
        assert c.currency == "USD"
        assert c.estimated_monthly_sales == 500

    @pytest.mark.asyncio
    async def test_discover_sends_correct_method_name(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"result": {"data": []}})

        _install_transport(monkeypatch, handler)
        await self._client().discover()

        assert captured["params"]["method"] == "1688.product.search"

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {"data": [{"offerId": "X"}]}})

        _install_transport(monkeypatch, handler)
        assert await self._client().discover() == []

    @pytest.mark.asyncio
    async def test_place_order_sends_correct_method_name_and_returns_supplier_order_id(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"result": {"orderId": "1688ORD-1"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().place_order(
            source_product_id="OFFER1688",
            quantity=1,
            shipping_name="Jane Doe",
            shipping_address_line1="1 Main St",
            shipping_address_line2=None,
            shipping_city="Karachi",
            shipping_country_code="PK",
            shipping_postal_code=None,
            shipping_phone="+923001234567",
        )

        assert result.supplier_order_id == "1688ORD-1"
        assert captured["params"]["method"] == "1688.trade.createOrder"
        assert captured["params"]["offerId"] == "OFFER1688"

    @pytest.mark.asyncio
    async def test_place_order_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {}})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().place_order(
                source_product_id="OFFER1688",
                quantity=1,
                shipping_name="Jane Doe",
                shipping_address_line1="1 Main St",
                shipping_address_line2=None,
                shipping_city="Karachi",
                shipping_country_code="PK",
                shipping_postal_code=None,
                shipping_phone="+923001234567",
            )

    @pytest.mark.asyncio
    async def test_get_order_status_sends_correct_method_name_and_maps_shipped(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["params"] = dict(request.url.params)
            return httpx.Response(
                200,
                json={"result": {"orderStatus": "SellerSent", "logisticsNo": "TRACK1688", "logisticsCompany": "SF Express"}},
            )

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("1688ORD-1")

        assert captured["params"]["method"] == "1688.trade.getOrderDetail"
        assert result.status == SupplierOrderStatus.SHIPPED
        assert result.tracking_number == "TRACK1688"
        assert result.tracking_carrier == "SF Express"

    @pytest.mark.asyncio
    async def test_get_order_status_unknown_status_defaults_to_placed(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": {"orderStatus": "some_new_status"}})

        _install_transport(monkeypatch, handler)
        result = await self._client().get_order_status("1688ORD-1")

        assert result.status == SupplierOrderStatus.PLACED
        assert result.tracking_number is None

    @pytest.mark.asyncio
    async def test_get_order_status_malformed_response_raises_supplier_order_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"result": None})

        _install_transport(monkeypatch, handler)
        with pytest.raises(SupplierOrderError):
            await self._client().get_order_status("1688ORD-1")


class TestTikTokShopClient:
    def _client(self, **overrides):
        defaults = dict(
            base_url="https://open-api.tiktokglobalshop.com",
            app_key="tt-app-key",
            app_secret="tt-app-secret",
            access_token="tt-access-token",
        )
        defaults.update(overrides)
        return TikTokShopClient(**defaults)

    def test_missing_config_raises_at_construction(self):
        with pytest.raises(TrendProviderError):
            TikTokShopClient(base_url="", app_key="", app_secret="", access_token="")

    def test_sign_matches_independently_computed_hmac_algorithm(self):
        # Recompute the documented TikTok Shop signing algorithm
        # independently here (not a memorized constant -- see this
        # session's AWS SigV4 test-vector lesson) so this test verifies
        # the real algorithm, not just that _sign() is self-consistent.
        import hashlib
        import hmac as hmac_module

        client = self._client()
        params = {"app_key": "tt-app-key", "timestamp": "1700000000", "page_size": "50"}

        signable = "".join(f"{k}{v}" for k, v in sorted(params.items()))
        sign_base = f"{TikTokShopClient._PATH}{signable}"
        sign_input = f"tt-app-secret{sign_base}tt-app-secret"
        expected = hmac_module.new(b"tt-app-secret", sign_input.encode("utf-8"), hashlib.sha256).hexdigest()

        assert client._sign(params) == expected

    def test_sign_ignores_sign_and_access_token_params(self):
        client = self._client()
        params = {"app_key": "tt-app-key", "timestamp": "1700000000", "page_size": "50"}
        with_extra = {**params, "sign": "irrelevant", "access_token": "irrelevant"}

        assert client._sign(params) == client._sign(with_extra)

    def test_different_secret_changes_signature(self):
        params = {"app_key": "tt-app-key", "timestamp": "1700000000", "page_size": "50"}
        sign_a = self._client(app_secret="secret-a")._sign(params)
        sign_b = self._client(app_secret="secret-b")._sign(params)

        assert sign_a != sign_b
        assert len(sign_a) == 64  # hex-encoded SHA-256 digest

    @pytest.mark.asyncio
    async def test_discover_sends_signed_request(self, monkeypatch):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["path"] = request.url.path
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"data": {"products": []}})

        _install_transport(monkeypatch, handler)
        await self._client().discover(limit=200)

        assert captured["path"] == "/product/202309/products/search"
        params = captured["params"]
        assert params["app_key"] == "tt-app-key"
        assert params["access_token"] == "tt-access-token"
        assert params["page_size"] == "100"  # capped at TikTok Shop's real page-size limit
        assert len(params["sign"]) == 64

    @pytest.mark.asyncio
    async def test_discover_parses_valid_candidates(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "products": [
                            {
                                "product_id": "TT1",
                                "product_name": "LED Strip Lights",
                                "description": "RGB strip lights",
                                "price": "12.50",
                                "currency": "USD",
                                "main_image_url": "https://cdn.example.com/led.jpg",
                                "rating": "4.6",
                                "review_count": 340,
                                "sold_count": 9000,
                            }
                        ]
                    }
                },
            )

        _install_transport(monkeypatch, handler)
        candidates = await self._client().discover()

        assert len(candidates) == 1
        c = candidates[0]
        assert c.source_product_id == "TT1"
        assert c.title == "LED Strip Lights"
        assert c.raw_cost == Decimal("12.50")
        assert c.currency == "USD"
        assert c.review_count == 340
        assert c.review_avg_rating == Decimal("4.6")
        assert c.estimated_monthly_sales == 9000

    @pytest.mark.asyncio
    async def test_discover_skips_malformed_entries(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"products": [{"product_id": "X"}]}})

        _install_transport(monkeypatch, handler)
        assert await self._client().discover() == []

    @pytest.mark.asyncio
    async def test_discover_raises_on_client_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="bad request")

        _install_transport(monkeypatch, handler)
        with pytest.raises(TrendProviderError, match="400"):
            await self._client().discover()
