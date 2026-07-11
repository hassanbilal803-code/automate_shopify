from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.ai.enrichment_client import (
    ClaudeEnrichmentDraft,
    EnrichmentRefused,
    EnrichmentValidationError,
    enrich_product,
)
from app.ai.spend_tracker import ClaudeSpendCapExceeded, record_spend
from app.core.config import Settings
from app.models.product import Product, ProductStatus
from app.schemas.enrichment import MarketLocale, ProductCategory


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

    async def parse(self, **kwargs):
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


def _product(**overrides) -> Product:
    defaults = dict(
        id=1,
        source_product_id="123",
        market=MarketLocale.INTERNATIONAL,
        category=ProductCategory.ELECTRONICS,
        status=ProductStatus.PENDING_ENRICHMENT,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=["https://cdn.example.com/a.jpg"],
        raw_title="wireless charger 15w fast",
        raw_description="A fast wireless charger",
    )
    defaults.update(overrides)
    return Product(**defaults)


def _creative_fields() -> dict:
    return dict(
        meta_title="Fast Wireless Charging Pad - Buy Now",
        meta_description="Charge your phone fast with our compact, universally compatible wireless charging pad.",
        image_alt_texts=["Wireless charging pad on a desk"],
        faqs=[
            {"question": "Is this compatible with my phone?", "answer": "Yes, it works with all Qi-enabled phones."},
            {"question": "How fast does it charge?", "answer": "Up to 15W fast charging on supported devices."},
        ],
    )


def _response(draft: ClaudeEnrichmentDraft, *, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(
        parsed_output=draft,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=200, output_tokens=100),
    )


@pytest.mark.asyncio
async def test_happy_path_returns_enriched_listing(monkeypatch):
    draft = ClaudeEnrichmentDraft(
        title="Fast Wireless Charging Pad 15W",
        bullet_points=["Charges in under 2 hours", "Universal Qi compatibility", "Compact travel design"],
        seo_search_terms=["wireless charger", "qi charger", "fast charging pad"],
        **_creative_fields(),
    )
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.enrichment_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    redis_client = _FakeRedis()
    listing = await enrich_product(_product(), redis_client=redis_client, settings=_settings())

    assert listing.title == draft.title
    assert listing.bullet_points == draft.bullet_points
    assert listing.source_product_id == "123"
    assert listing.market == MarketLocale.INTERNATIONAL
    # spend was recorded against the cap
    assert await redis_client.get(list(redis_client._store.keys())[0]) is not None


@pytest.mark.asyncio
async def test_refusal_raises_enrichment_refused(monkeypatch):
    draft = ClaudeEnrichmentDraft(
        title="placeholder title text",
        bullet_points=["a bullet", "another bullet", "third bullet"],
        seo_search_terms=["term one", "term two", "term three"],
        **_creative_fields(),
    )
    fake_client = _FakeAsyncAnthropic(
        response=_response(draft, stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    )
    monkeypatch.setattr("app.ai.enrichment_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    with pytest.raises(EnrichmentRefused) as exc_info:
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "cyber"


@pytest.mark.asyncio
async def test_duplicate_bullets_fail_revalidation(monkeypatch):
    draft = ClaudeEnrichmentDraft(
        title="Fast Wireless Charging Pad 15W",
        bullet_points=["same bullet text", "same bullet text", "third bullet text"],
        seo_search_terms=["term one", "term two", "term three"],
        **_creative_fields(),
    )
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.enrichment_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    with pytest.raises(EnrichmentValidationError):
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=_settings())


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_claude(monkeypatch):
    def _boom(**kw):
        raise AssertionError("should not construct an Anthropic client once the spend cap is hit")

    monkeypatch.setattr("app.ai.enrichment_client.anthropic.AsyncAnthropic", _boom)

    redis_client = _FakeRedis()
    settings = _settings(CLAUDE_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(ClaudeSpendCapExceeded):
        await enrich_product(_product(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    from app.ai.enrichment_client import EnrichmentError

    settings = _settings(ANTHROPIC_API_KEY=None)
    with pytest.raises(EnrichmentError):
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=settings)
