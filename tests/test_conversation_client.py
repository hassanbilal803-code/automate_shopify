from decimal import Decimal

import pytest

from app.ai.conversation_client import (
    ConversationDraft,
    ConversationError,
    ConversationRefused,
    generate_conversation_reply,
)
from app.ai.spend_tracker import AISpendCapExceeded, record_spend
from app.core.config import Settings
from app.integrations.ai.base import AIGenerationResult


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


def _result(draft: ConversationDraft | None, *, refused=False, refusal_reason=None) -> AIGenerationResult:
    return AIGenerationResult(
        parsed=draft, input_tokens=150, output_tokens=60, refused=refused, refusal_reason=refusal_reason
    )


def _call_kwargs(**overrides) -> dict:
    defaults = dict(
        order_status="pending_confirmation",
        product_titles=["Fast Wireless Charging Pad"],
        bullet_points=["Fast charging", "Compact design"],
        faqs=[{"question": "Is this waterproof?", "answer": "Yes, IPX4 rated."}],
        customer_message="Is this waterproof?",
    )
    defaults.update(overrides)
    return defaults


@pytest.mark.asyncio
async def test_generate_conversation_reply_happy_path(monkeypatch):
    draft = ConversationDraft(reply="Yes, it's IPX4 rated for splash resistance.", can_answer_confidently=True)
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.conversation_client.get_ai_provider", lambda settings: fake_provider)

    result = await generate_conversation_reply(
        **_call_kwargs(), redis_client=_FakeRedis(), settings=_settings()
    )
    assert result.reply == draft.reply
    assert result.can_answer_confidently is True


@pytest.mark.asyncio
async def test_low_confidence_draft_is_returned_not_raised(monkeypatch):
    """can_answer_confidently=False is an expected outcome, not a failure -- the caller decides what to do with it."""
    draft = ConversationDraft(reply="I'm not sure about that.", can_answer_confidently=False)
    fake_provider = _FakeAIProvider(result=_result(draft))
    monkeypatch.setattr("app.ai.conversation_client.get_ai_provider", lambda settings: fake_provider)

    result = await generate_conversation_reply(
        **_call_kwargs(customer_message="Can I get a full refund and a discount?"),
        redis_client=_FakeRedis(),
        settings=_settings(),
    )
    assert result.can_answer_confidently is False


@pytest.mark.asyncio
async def test_refusal_raises_conversation_refused(monkeypatch):
    fake_provider = _FakeAIProvider(result=_result(None, refused=True, refusal_reason="SAFETY"))
    monkeypatch.setattr("app.ai.conversation_client.get_ai_provider", lambda settings: fake_provider)

    with pytest.raises(ConversationRefused) as exc_info:
        await generate_conversation_reply(**_call_kwargs(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "SAFETY"


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_provider(monkeypatch):
    def _boom(settings):
        raise AssertionError("should not construct an AI provider once the spend cap is hit")

    monkeypatch.setattr("app.ai.conversation_client.get_ai_provider", _boom)

    redis_client = _FakeRedis()
    settings = _settings(AI_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(AISpendCapExceeded):
        await generate_conversation_reply(**_call_kwargs(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    settings = _settings(GEMINI_API_KEY=None)
    with pytest.raises(ConversationError):
        await generate_conversation_reply(**_call_kwargs(), redis_client=_FakeRedis(), settings=settings)
