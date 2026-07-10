"""Tests app.integrations.trend_providers's HTTP-based clients (mocked transport) and the documented-blocked stubs."""
from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from app.integrations.trend_providers import (
    AliExpressClient,
    AmazonBestSellersProvider,
    CJdropshippingClient,
    GoogleTrendsProvider,
    PinterestTrendsProvider,
    SupplierOrderError,
    SupplierOrderStatus,
    TikTokTrendProvider,
    TrendProviderError,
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
        assert candidates[0].source_product_id == "google_trends:Wireless Earbuds"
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
