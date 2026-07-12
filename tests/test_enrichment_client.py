from decimal import Decimal

import pytest

from app.ai.enrichment_client import (
    EnrichmentDraft,
    EnrichmentRefused,
    EnrichmentValidationError,
    enrich_product,
)
from app.ai.spend_tracker import AISpendCapExceeded, record_spend
from app.core.config import Settings
from app.integrations.ai.base import AIGenerationResult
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


class _FakeAIProvider:
    def __init__(self, *, result=None, exc=None):
        self._result = result
        self._exc = exc

    async def generate_structured(self, **kwargs):
        if self._exc is not None:
            raise self._exc
        return self._result


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        GEMINI_API_KEY="test-key",
        AI_DAILY_SPEND_CAP_USD=25.0,
        AI_INPUT_PRICE_PER_MTOK_USD=3.0,
        AI_OUTPUT_PRICE_PER_MTOK_USD=15.0,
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


def _result(draft: EnrichmentDraft | None, *, refused=False, refusal_reason=None) -> AIGenerationResult:
    return AIGenerationResult(
        parsed=draft, input_tokens=200, output_tokens=100, refused=refused, refusal_reason=refusal_reason
    )


@pytest.mark.asyncio
async def test_happy_path_returns_enriched_listing(monkeypatch):
    draft = EnrichmentDraft(
        title="Fast Wireless Charging Pad 15W",
        bullet_points=["Charges in under 2 hours", "Universal Qi compatibility", "Compact travel design"],
        seo_search_terms=["wireless charger", "qi charger", "fast charging pad"],
        **_creative_fields(),
    )
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.enrichment_client.get_ai_provider", lambda settings: fake_provider)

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
    fake_provider = _FakeAIProvider(result=_result(None, refused=True, refusal_reason="SAFETY"))
    monkeypatch.setattr("app.ai.enrichment_client.get_ai_provider", lambda settings: fake_provider)

    with pytest.raises(EnrichmentRefused) as exc_info:
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "SAFETY"


@pytest.mark.asyncio
async def test_duplicate_bullets_fail_revalidation(monkeypatch):
    draft = EnrichmentDraft(
        title="Fast Wireless Charging Pad 15W",
        bullet_points=["same bullet text", "same bullet text", "third bullet text"],
        seo_search_terms=["term one", "term two", "term three"],
        **_creative_fields(),
    )
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.enrichment_client.get_ai_provider", lambda settings: fake_provider)

    with pytest.raises(EnrichmentValidationError):
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=_settings())


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_provider(monkeypatch):
    def _boom(settings):
        raise AssertionError("should not construct an AI provider once the spend cap is hit")

    monkeypatch.setattr("app.ai.enrichment_client.get_ai_provider", _boom)

    redis_client = _FakeRedis()
    settings = _settings(AI_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(AISpendCapExceeded):
        await enrich_product(_product(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    from app.ai.enrichment_client import EnrichmentError

    settings = _settings(GEMINI_API_KEY=None)
    with pytest.raises(EnrichmentError):
        await enrich_product(_product(), redis_client=_FakeRedis(), settings=settings)
