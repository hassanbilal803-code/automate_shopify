from decimal import Decimal

import pytest

from app.ai.ad_copy_client import AdCopyDraft, AdCopyError, AdCopyRefused, generate_ad_copy, rewrite_ad_copy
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
        category=ProductCategory.HOME,
        status=ProductStatus.ACTIVE,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=["https://cdn.example.com/a.jpg"],
        raw_title="wireless charger",
        title="Fast Wireless Charging Pad",
        bullet_points=["Fast charging", "Compact design", "Wide compatibility"],
    )
    defaults.update(overrides)
    return Product(**defaults)


def _result(draft: AdCopyDraft | None, *, refused=False, refusal_reason=None) -> AIGenerationResult:
    return AIGenerationResult(
        parsed=draft, input_tokens=100, output_tokens=50, refused=refused, refusal_reason=refusal_reason
    )


@pytest.mark.asyncio
async def test_generate_ad_copy_happy_path(monkeypatch):
    draft = AdCopyDraft(headline="Fast Wireless Charging Pad", body="Charges your phone in under two hours.")
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.ad_copy_client.get_ai_provider", lambda settings: fake_provider)

    result = await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert result.headline == draft.headline
    assert result.body == draft.body


@pytest.mark.asyncio
async def test_rewrite_ad_copy_happy_path(monkeypatch):
    draft = AdCopyDraft(headline="Reliable Wireless Charging Pad", body="Charges your phone efficiently.")
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.ad_copy_client.get_ai_provider", lambda settings: fake_provider)

    result = await rewrite_ad_copy(
        previous_headline="Guaranteed Results Charging Pad",
        previous_body="This miracle cure for dead batteries.",
        violated_keyword="miracle cure",
        redis_client=_FakeRedis(),
        settings=_settings(),
    )
    assert result.headline == draft.headline


@pytest.mark.asyncio
async def test_refusal_raises_ad_copy_refused(monkeypatch):
    fake_provider = _FakeAIProvider(result=_result(None, refused=True, refusal_reason="SAFETY"))
    monkeypatch.setattr("app.ai.ad_copy_client.get_ai_provider", lambda settings: fake_provider)

    with pytest.raises(AdCopyRefused) as exc_info:
        await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "SAFETY"


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_provider(monkeypatch):
    def _boom(settings):
        raise AssertionError("should not construct an AI provider once the spend cap is hit")

    monkeypatch.setattr("app.ai.ad_copy_client.get_ai_provider", _boom)

    redis_client = _FakeRedis()
    settings = _settings(AI_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(AISpendCapExceeded):
        await generate_ad_copy(_product(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    settings = _settings(GEMINI_API_KEY=None)
    with pytest.raises(AdCopyError):
        await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=settings)
