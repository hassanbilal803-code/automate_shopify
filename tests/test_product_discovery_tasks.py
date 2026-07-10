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
    cjdropshipping_api_base_url = "https://cj.example.com"
    cjdropshipping_api_key = "cj-key"
    aliexpress_api_base_url = None
    aliexpress_api_key = None
    product_discovery_enable_google_trends = False
    product_discovery_min_score = 60.0
    product_discovery_min_supplier_rating = 3.0
    product_discovery_max_shipping_days = 45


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

        providers = tasks_module._build_providers(_Settings())
        assert set(providers.keys()) == {"cjdropshipping", "aliexpress"}

    def test_google_trends_excluded_unless_explicitly_enabled(self):
        providers = tasks_module._build_providers(_FakeSettings())
        assert "google_trends" not in providers

        class _EnabledSettings(_FakeSettings):
            cjdropshipping_api_base_url = None
            cjdropshipping_api_key = None
            product_discovery_enable_google_trends = True

        providers = tasks_module._build_providers(_EnabledSettings())
        assert "google_trends" in providers
