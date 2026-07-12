"""
Tests the Module 1 discovery task orchestration by monkeypatching the
repository layer, the provider clients, and the alerting module -- same
"fake the I/O boundary" approach used for the other Celery task tests.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from app.integrations.trend_providers import DiscoveredProductCandidate, TrendProviderError
from app.models.product import Product
from app.schemas.enrichment import MarketLocale, ProductCategory
from app.tasks import product_discovery_tasks as tasks_module


def _candidate(**overrides) -> DiscoveredProductCandidate:
    defaults = dict(
        source_product_id="CJ1",
        title="Wireless Charging Pad",
        description="A fast charger",
        raw_cost=Decimal("5.00"),
        currency="USD",
        image_urls=["https://cdn.example.com/a.jpg"],
        category_hint=None,
        supplier_rating=Decimal("4.5"),
        shipping_days=7,
        review_count=200,
        review_avg_rating=Decimal("4.7"),
        estimated_monthly_sales=500,
        competition_score=Decimal("0.2"),
    )
    defaults.update(overrides)
    return DiscoveredProductCandidate(**defaults)


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    redis_url = "redis://localhost:6379/0"
    cjdropshipping_api_base_url = "https://cj.example.com"
    cjdropshipping_api_key = "cj-key"
    aliexpress_api_base_url = None
    aliexpress_api_key = None
    temu_api_base_url = None
    temu_api_key = None
    etsy_api_base_url = None
    etsy_api_key = None
    amazon_paapi_access_key = None
    amazon_paapi_secret_key = None
    amazon_paapi_partner_tag = None
    amazon_paapi_region = "us-east-1"
    amazon_paapi_host = "webservices.amazon.com"
    alibaba_api_base_url = None
    alibaba_app_key = None
    alibaba_app_secret = None
    a1688_api_base_url = None
    a1688_app_key = None
    a1688_app_secret = None
    tiktok_shop_api_base_url = None
    tiktok_shop_app_key = None
    tiktok_shop_app_secret = None
    tiktok_shop_access_token = None
    cny_to_usd_rate = 0.14
    product_discovery_enable_google_trends = False
    product_discovery_enable_web_search = False
    gemini_api_key = None
    gemini_model = "gemini-2.5-flash"
    ai_daily_spend_cap_usd = 25.0
    ai_input_price_per_mtok_usd = 3.0
    ai_output_price_per_mtok_usd = 15.0
    product_discovery_min_score = 60.0
    product_discovery_min_supplier_rating = 3.0
    product_discovery_max_shipping_days = 45
    product_discovery_max_new_products_per_run = 20


class _FakeRedisClient:
    async def aclose(self):
        pass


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
    monkeypatch.setattr(tasks_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())

    created = []

    async def fake_create_discovered_product(session, **kwargs):
        created.append(kwargs)
        return Product(id=len(created), **kwargs)

    monkeypatch.setattr(tasks_module.product_repo, "create_discovered_product", fake_create_discovered_product)

    import app.services.alerting as alerting_module

    alerts = []

    async def fake_create_alert(session, **kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    enqueued = []
    import app.tasks.product_pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module.process_product_created, "delay", lambda product_id: enqueued.append(product_id))

    return {"created": created, "alerts": alerts, "enqueued": enqueued}


def _wire_cj_provider(monkeypatch, *, candidates=None, error=None):
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def discover(self, *, category=None, limit=50):
            if error is not None:
                raise error
            return candidates or []

    monkeypatch.setattr(tasks_module, "CJdropshippingClient", _FakeClient)


def _wire_aliexpress_provider(monkeypatch, *, candidates=None, error=None):
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def discover(self, *, category=None, limit=50):
            if error is not None:
                raise error
            return candidates or []

    monkeypatch.setattr(tasks_module, "AliExpressClient", _FakeClient)


def test_accepted_candidate_creates_product_and_enqueues_pipeline(monkeypatch, _wire_common):
    _wire_cj_provider(monkeypatch, candidates=[_candidate()])

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 1}
    assert len(_wire_common["created"]) == 1
    created = _wire_common["created"][0]
    assert created["source_product_id"] == "cjdropshipping:CJ1"
    assert created["origin"] == "discovery:cjdropshipping"
    assert created["market"] == MarketLocale.INTERNATIONAL
    assert len(_wire_common["enqueued"]) == 1


def test_candidate_source_url_is_passed_through_to_create_discovered_product(monkeypatch, _wire_common):
    """
    Real link back to the original listing (user's explicit ask) -- must
    survive from the provider's candidate all the way to the repository
    call, not get dropped along the way.
    """
    _wire_cj_provider(
        monkeypatch, candidates=[_candidate(source_url="https://cjdropshipping.com/product/CJ1.html")]
    )

    asyncio.run(tasks_module._discover_trending_products_async())

    created = _wire_common["created"][0]
    assert created["source_url"] == "https://cjdropshipping.com/product/CJ1.html"


def test_candidate_without_source_url_passes_none_through(monkeypatch, _wire_common):
    """Most providers still genuinely have no per-listing URL (documented placeholder schemas) -- None, not omitted."""
    _wire_cj_provider(monkeypatch, candidates=[_candidate()])

    asyncio.run(tasks_module._discover_trending_products_async())

    created = _wire_common["created"][0]
    assert created["source_url"] is None


def test_rejected_candidate_is_not_created(monkeypatch, _wire_common):
    _wire_cj_provider(monkeypatch, candidates=[_candidate(title="Replica Designer Watch")])

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 0}
    assert _wire_common["created"] == []
    assert _wire_common["enqueued"] == []


def test_low_scoring_candidate_is_not_created(monkeypatch, _wire_common):
    # Profit margin alone (present for any positive cost) asymptotically
    # approaches ~66.7 and never drops below the 60 default threshold by
    # itself -- pairing it with a genuinely bad supplier rating (the
    # only other populated component) pulls the weighted average below
    # threshold: (20*~66.8 + 15*~2)/(20+15) ≈ 39.
    _wire_cj_provider(
        monkeypatch,
        candidates=[
            _candidate(
                supplier_rating=Decimal("0.1"),
                shipping_days=None,
                review_count=None,
                review_avg_rating=None,
                estimated_monthly_sales=None,
                competition_score=None,
                raw_cost=Decimal("500.00"),
            )
        ],
    )

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 0}
    assert _wire_common["created"] == []


def test_provider_failure_alerts_and_continues(monkeypatch, _wire_common):
    _wire_cj_provider(monkeypatch, error=TrendProviderError("simulated outage"))

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 0}
    assert len(_wire_common["alerts"]) == 1
    assert _wire_common["alerts"][0]["name"] == "product_discovery_provider_failed"


def test_no_providers_configured_returns_empty(monkeypatch, _wire_common):
    class _NoProviderSettings(_FakeSettings):
        cjdropshipping_api_base_url = None
        cjdropshipping_api_key = None

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _NoProviderSettings())

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {}
    assert _wire_common["created"] == []


class TestBuildProviders:
    def test_includes_configured_providers_only(self):
        class _Settings(_FakeSettings):
            aliexpress_api_base_url = "https://ali.example.com"
            aliexpress_api_key = "ali-key"

        providers = tasks_module._build_providers(_Settings(), _FakeRedisClient())
        assert set(providers.keys()) == {"cjdropshipping", "aliexpress"}

    def test_google_trends_excluded_unless_explicitly_enabled(self):
        providers = tasks_module._build_providers(_FakeSettings(), _FakeRedisClient())
        assert "google_trends" not in providers

        class _EnabledSettings(_FakeSettings):
            cjdropshipping_api_base_url = None
            cjdropshipping_api_key = None
            product_discovery_enable_google_trends = True

        providers = tasks_module._build_providers(_EnabledSettings(), _FakeRedisClient())
        assert "google_trends" in providers

    def test_web_trend_search_excluded_unless_enabled_and_api_key_configured(self):
        providers = tasks_module._build_providers(_FakeSettings(), _FakeRedisClient())
        assert "web_trend_search" not in providers

        class _EnabledNoKeySettings(_FakeSettings):
            cjdropshipping_api_base_url = None
            cjdropshipping_api_key = None
            product_discovery_enable_web_search = True
            gemini_api_key = None

        providers = tasks_module._build_providers(_EnabledNoKeySettings(), _FakeRedisClient())
        assert "web_trend_search" not in providers  # enabled but no API key -- still excluded

        class _EnabledWithKeySettings(_FakeSettings):
            cjdropshipping_api_base_url = None
            cjdropshipping_api_key = None
            product_discovery_enable_web_search = True
            gemini_api_key = "test-key"

        providers = tasks_module._build_providers(_EnabledWithKeySettings(), _FakeRedisClient())
        assert "web_trend_search" in providers

    def test_temu_and_etsy_included_when_configured(self):
        class _Settings(_FakeSettings):
            temu_api_base_url = "https://temu.example.com"
            temu_api_key = "temu-key"
            etsy_api_base_url = "https://openapi.etsy.com"
            etsy_api_key = "etsy-key"

        providers = tasks_module._build_providers(_Settings(), _FakeRedisClient())
        assert "temu" in providers
        assert "etsy" in providers

    def test_amazon_paapi_requires_all_three_credentials(self):
        class _PartialSettings(_FakeSettings):
            amazon_paapi_access_key = "AKIATEST"
            amazon_paapi_secret_key = "secret"
            # partner_tag intentionally left unset

        providers = tasks_module._build_providers(_PartialSettings(), _FakeRedisClient())
        assert "amazon_paapi" not in providers

        class _FullSettings(_FakeSettings):
            amazon_paapi_access_key = "AKIATEST"
            amazon_paapi_secret_key = "secret"
            amazon_paapi_partner_tag = "mytag-20"

        providers = tasks_module._build_providers(_FullSettings(), _FakeRedisClient())
        assert "amazon_paapi" in providers

    def test_alibaba_and_1688_included_when_configured(self):
        class _Settings(_FakeSettings):
            alibaba_api_base_url = "https://gw.alibaba.com/openapi"
            alibaba_app_key = "ali-app-key"
            alibaba_app_secret = "ali-app-secret"
            a1688_api_base_url = "https://gw.open.1688.com/openapi"
            a1688_app_key = "1688-app-key"
            a1688_app_secret = "1688-app-secret"

        providers = tasks_module._build_providers(_Settings(), _FakeRedisClient())
        assert "alibaba" in providers
        assert "1688" in providers

    def test_tiktok_shop_requires_all_four_credentials(self):
        class _PartialSettings(_FakeSettings):
            tiktok_shop_api_base_url = "https://open-api.tiktokglobalshop.com"
            tiktok_shop_app_key = "tt-app-key"
            tiktok_shop_app_secret = "tt-app-secret"
            # access_token intentionally left unset

        providers = tasks_module._build_providers(_PartialSettings(), _FakeRedisClient())
        assert "tiktok_shop" not in providers

        class _FullSettings(_FakeSettings):
            tiktok_shop_api_base_url = "https://open-api.tiktokglobalshop.com"
            tiktok_shop_app_key = "tt-app-key"
            tiktok_shop_app_secret = "tt-app-secret"
            tiktok_shop_access_token = "tt-access-token"

        providers = tasks_module._build_providers(_FullSettings(), _FakeRedisClient())
        assert "tiktok_shop" in providers


def test_same_product_from_two_providers_keeps_cheapest_supplier(monkeypatch, _wire_common):
    class _AliexpressEnabledSettings(_FakeSettings):
        aliexpress_api_base_url = "https://ali.example.com"
        aliexpress_api_key = "ali-key"

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _AliexpressEnabledSettings())
    _wire_cj_provider(monkeypatch, candidates=[_candidate(source_product_id="CJ1", title="Wireless Charging Pad", raw_cost=Decimal("8.00"))])
    _wire_aliexpress_provider(
        monkeypatch, candidates=[_candidate(source_product_id="ALI1", title="wireless charging pad", raw_cost=Decimal("5.00"))]
    )

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 0, "aliexpress": 1}
    assert len(_wire_common["created"]) == 1
    assert _wire_common["created"][0]["source_product_id"] == "aliexpress:ALI1"


def test_more_accepted_candidates_than_cap_keeps_only_top_scoring(monkeypatch, _wire_common):
    class _LowCapSettings(_FakeSettings):
        product_discovery_max_new_products_per_run = 2

    monkeypatch.setattr(tasks_module, "get_settings", lambda: _LowCapSettings())
    _wire_cj_provider(
        monkeypatch,
        candidates=[
            _candidate(source_product_id="CJ1", title="Product One", estimated_monthly_sales=100),
            _candidate(source_product_id="CJ2", title="Product Two", estimated_monthly_sales=500),
            _candidate(source_product_id="CJ3", title="Product Three", estimated_monthly_sales=900),
        ],
    )

    result = asyncio.run(tasks_module._discover_trending_products_async())

    assert result == {"cjdropshipping": 2}
    assert len(_wire_common["created"]) == 2
    created_ids = {c["source_product_id"] for c in _wire_common["created"]}
    # The two highest-popularity (hence highest-scoring) candidates survive the cap.
    assert created_ids == {"cjdropshipping:CJ2", "cjdropshipping:CJ3"}


def test_max_new_products_override_wins_over_settings_default(monkeypatch, _wire_common):
    """
    scripts/discover_products.py's whole reason to exist: a human-chosen
    count for one specific run, distinct from the fixed
    PRODUCT_DISCOVERY_MAX_NEW_PRODUCTS_PER_RUN every Celery-beat-scheduled
    sweep uses. The settings default here (20) would keep all 3
    candidates -- the override (1) must still win.
    """
    _wire_cj_provider(
        monkeypatch,
        candidates=[
            _candidate(source_product_id="CJ1", title="Product One", estimated_monthly_sales=100),
            _candidate(source_product_id="CJ2", title="Product Two", estimated_monthly_sales=500),
            _candidate(source_product_id="CJ3", title="Product Three", estimated_monthly_sales=900),
        ],
    )

    result = asyncio.run(tasks_module._discover_trending_products_async(max_new_products=1))

    assert result == {"cjdropshipping": 1}
    assert len(_wire_common["created"]) == 1
    assert _wire_common["created"][0]["source_product_id"] == "cjdropshipping:CJ3"
