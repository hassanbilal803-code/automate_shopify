from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.ai.conversation_client import (
    ClaudeConversationDraft,
    ConversationError,
    ConversationRefused,
    generate_conversation_reply,
)
from app.ai.spend_tracker import ClaudeSpendCapExceeded, record_spend
from app.core.config import Settings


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


def _response(draft: ClaudeConversationDraft, *, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(
        parsed_output=draft,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=150, output_tokens=60),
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
    draft = ClaudeConversationDraft(reply="Yes, it's IPX4 rated for splash resistance.", can_answer_confidently=True)
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.conversation_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    result = await generate_conversation_reply(
        **_call_kwargs(), redis_client=_FakeRedis(), settings=_settings()
    )
    assert result.reply == draft.reply
    assert result.can_answer_confidently is True


@pytest.mark.asyncio
async def test_low_confidence_draft_is_returned_not_raised(monkeypatch):
    """can_answer_confidently=False is an expected outcome, not a failure -- the caller decides what to do with it."""
    draft = ClaudeConversationDraft(reply="I'm not sure about that.", can_answer_confidently=False)
    fake_client = _FakeAsyncAnthropic(response=_response(draft))
    monkeypatch.setattr("app.ai.conversation_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    result = await generate_conversation_reply(
        **_call_kwargs(customer_message="Can I get a full refund and a discount?"),
        redis_client=_FakeRedis(),
        settings=_settings(),
    )
    assert result.can_answer_confidently is False


@pytest.mark.asyncio
async def test_refusal_raises_conversation_refused(monkeypatch):
    draft = ClaudeConversationDraft(reply="placeholder", can_answer_confidently=True)
    fake_client = _FakeAsyncAnthropic(
        response=_response(draft, stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    )
    monkeypatch.setattr("app.ai.conversation_client.anthropic.AsyncAnthropic", lambda **kw: fake_client)

    with pytest.raises(ConversationRefused) as exc_info:
        await generate_conversation_reply(**_call_kwargs(), redis_client=_FakeRedis(), settings=_settings())
    assert exc_info.value.category == "cyber"


@pytest.mark.asyncio
async def test_spend_cap_exceeded_short_circuits_before_calling_claude(monkeypatch):
    def _boom(**kw):
        raise AssertionError("should not construct an Anthropic client once the spend cap is hit")

    monkeypatch.setattr("app.ai.conversation_client.anthropic.AsyncAnthropic", _boom)

    redis_client = _FakeRedis()
    settings = _settings(CLAUDE_DAILY_SPEND_CAP_USD=1.0)
    await record_spend(redis_client, Decimal("1.0"))

    with pytest.raises(ClaudeSpendCapExceeded):
        await generate_conversation_reply(**_call_kwargs(), redis_client=redis_client, settings=settings)


@pytest.mark.asyncio
async def test_missing_api_key_raises_before_any_call():
    settings = _settings(ANTHROPIC_API_KEY=None)
    with pytest.raises(ConversationError):
        await generate_conversation_reply(**_call_kwargs(), redis_client=_FakeRedis(), settings=settings)
