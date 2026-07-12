from decimal import Decimal

import pytest

from app.ai.attribute_inference_client import (
    AttributeInferenceDraft,
    AttributeInferenceError,
    AttributeInferenceRefused,
    InferredAttribute,
    infer_product_attributes,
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
        category=ProductCategory.HOME,
        status=ProductStatus.PENDING_ENRICHMENT,
        raw_cost=Decimal("5.00"),
        currency="USD",
        raw_image_urls=["https://cdn.example.com/a.jpg"],
        raw_title="bamboo cutting board",
        raw_description="A durable bamboo cutting board",
    )
    defaults.update(overrides)
    return Product(**defaults)


def _result(draft: AttributeInferenceDraft | None, *, refused=False, refusal_reason=None) -> AIGenerationResult:
    return AIGenerationResult(
        parsed=draft, input_tokens=200, output_tokens=100, refused=refused, refusal_reason=refusal_reason
    )


@pytest.mark.asyncio
async def test_happy_path_returns_draft_with_only_confident_attributes(monkeypatch):
    draft = AttributeInferenceDraft(
        material=InferredAttribute(value="Bamboo Wood", confidence=0.99),
        care_instructions=InferredAttribute(value="Hand wash only", confidence=0.95),
    )
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.attribute_inference_client.get_ai_provider", lambda settings: fake_provider)

    redis_client = _FakeRedis()
    result = await infer_product_attributes(_product(), redis_client=redis_client, settings=_settings())

    assert result.material.value == "Bamboo Wood"
    assert result.material.confidence == 0.99
    assert result.color is None
    assert result.pattern is None
    assert result.safety_certifications is None
    # spend was recorded against the cap
    assert await redis_client.get(list(redis_client._store.keys())[0]) is not None


@pytest.mark.asyncio
async def test_refusal_raises_attribute_inference_refused(monkeypatch):
    fake_provider = _FakeAIProvider(result=_result(None, refused=True, refusal_reason="SAFETY"))
    monkeypatch.setattr("app.ai.attribute_inference_client.get_ai_provider", lambda settings: fake_provider)

    with pytest.raises(AttributeInferenceRefused) as exc_info:
        await infer_product_attributes(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "SAFETY"


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_provider(monkeypatch):
    def _boom(settings):
        raise AssertionError("should not construct an AI provider once the spend cap is hit")

    monkeypatch.setattr("app.ai.attribute_inference_client.get_ai_provider", _boom)

    redis_client = _FakeRedis()
    settings = _settings(AI_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(AISpendCapExceeded):
        await infer_product_attributes(_product(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    settings = _settings(GEMINI_API_KEY=None)
    with pytest.raises(AttributeInferenceError):
        await infer_product_attributes(_product(), redis_client=_FakeRedis(), settings=settings)


def test_build_user_prompt_includes_valid_color_pattern_lists_when_given():
    from app.ai.attribute_inference_client import _build_user_prompt

    prompt = _build_user_prompt(_product(), valid_colors=["Black", "White"], valid_patterns=["Solid", "Striped"])
    assert "Black, White" in prompt
    assert "Solid, Striped" in prompt


def test_build_user_prompt_omits_valid_value_lines_when_not_given():
    from app.ai.attribute_inference_client import _build_user_prompt

    prompt = _build_user_prompt(_product())
    assert "Real allowed values" not in prompt


@pytest.mark.asyncio
async def test_infer_product_attributes_passes_valid_lists_into_prompt(monkeypatch):
    captured_prompts = []

    class _CapturingProvider:
        async def generate_structured(self, *, system_prompt, user_prompt, response_schema, max_tokens):
            captured_prompts.append(user_prompt)
            return _result(AttributeInferenceDraft())

    monkeypatch.setattr("app.ai.attribute_inference_client.get_ai_provider", lambda settings: _CapturingProvider())

    await infer_product_attributes(
        _product(),
        redis_client=_FakeRedis(),
        settings=_settings(),
        valid_colors=["Black", "White"],
        valid_patterns=["Solid"],
    )

    assert "Black, White" in captured_prompts[0]
    assert "Solid" in captured_prompts[0]


def test_inferred_attribute_rejects_confidence_out_of_range():
    with pytest.raises(Exception):
        InferredAttribute(value="Black", confidence=1.5)


def test_draft_forbids_unknown_attribute_keys():
    with pytest.raises(Exception):
        AttributeInferenceDraft(**{"weight_kg": {"value": "2", "confidence": 0.9}})
