from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.ai.ad_copy_client import AdCopyError, AdCopyRefused, ClaudeAdCopyDraft, generate_ad_copy, rewrite_ad_copy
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


def _response(draft: ClaudeAdCopyDraft, *, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(
        parsed_output=draft,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=100, output_tokens=50),
    )


@pytest.mark.asyncio
async def test_generate_ad_copy_happy_path(monkeypatch):
    draft = ClaudeAdCopyDraft(headline="Fast Wireless Charging Pad", body="Charges your phone in under two hours.")
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.ad_copy_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    result = await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert result.headline == draft.headline
    assert result.body == draft.body


@pytest.mark.asyncio
async def test_rewrite_ad_copy_happy_path(monkeypatch):
    draft = ClaudeAdCopyDraft(headline="Reliable Wireless Charging Pad", body="Charges your phone efficiently.")
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.ad_copy_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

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
    draft = ClaudeAdCopyDraft(headline="placeholder headline", body="placeholder body text here")
    fake_client = _FakeAsyncAnthropic(
        response=_response(draft, stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    )
    monkeypatch.setattr("app.ai.ad_copy_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    with pytest.raises(AdCopyRefused) as exc_info:
        await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "cyber"


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_claude(monkeypatch):
    def _boom(**kw):
        raise AssertionError("should not construct an Anthropic client once the spend cap is hit")

    monkeypatch.setattr("app.ai.ad_copy_client.anthropic.AsyncAnthropic", _boom)

    redis_client = _FakeRedis()
    settings = _settings(CLAUDE_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(ClaudeSpendCapExceeded):
        await generate_ad_copy(_product(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    settings = _settings(ANTHROPIC_API_KEY=None)
    with pytest.raises(AdCopyError):
        await generate_ad_copy(_product(), redis_client=_FakeRedis(), settings=settings)
