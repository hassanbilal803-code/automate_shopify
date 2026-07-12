"""Tests app.integrations.ai.gemini.GeminiProvider directly: structured-output
parsing (manual, from response.text -- see GeminiProvider.generate_structured's
comment on why `.parsed` is never trusted), refusal mapping, markdown-fence
stripping, and rate-limit retry -- the pieces every app/ai/* caller now
depends on indirectly through the AIProvider abstraction."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import errors, types
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.integrations.ai.base import AIProviderError
from app.integrations.ai.gemini import GeminiProvider


class _Draft(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field(min_length=1)


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        GEMINI_API_KEY="test-key",
        GEMINI_MODEL="gemini-3.5-flash",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _response(
    *,
    text=None,
    finish_reason=types.FinishReason.STOP,
    has_candidates=True,
    block_reason=None,
    input_tokens=100,
    output_tokens=50,
):
    candidate = SimpleNamespace(finish_reason=finish_reason)
    return SimpleNamespace(
        # `.parsed` is intentionally never set here -- GeminiProvider never
        # reads it (see its own docstring on why: it's only populated when
        # a Python type, not the plain-dict `response_json_schema` this
        # provider actually sends, is used).
        text=text,
        candidates=[candidate] if has_candidates else [],
        usage_metadata=SimpleNamespace(prompt_token_count=input_tokens, candidates_token_count=output_tokens),
        prompt_feedback=SimpleNamespace(block_reason=block_reason) if not has_candidates else None,
    )


class _FakeModels:
    def __init__(self, *, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.calls: list[dict] = []

    async def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self._exc is not None:
            raise self._exc
        return self._response


class _FakeGenaiClient:
    def __init__(self, models):
        self.aio = SimpleNamespace(models=models)


def _install_fake_client(monkeypatch, *, response=None, exc=None) -> _FakeModels:
    fake_models = _FakeModels(response=response, exc=exc)
    monkeypatch.setattr("app.integrations.ai.gemini.genai.Client", lambda api_key: _FakeGenaiClient(fake_models))
    return fake_models


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Retries in these tests should be instant, not wait out the real exponential backoff."""

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr("app.core.retry.asyncio.sleep", _noop)


def test_missing_api_key_raises_at_construction():
    with pytest.raises(AIProviderError, match="not configured"):
        GeminiProvider(settings=_settings(GEMINI_API_KEY=None))


@pytest.mark.asyncio
async def test_structured_output_happy_path(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(text='{"value": "hello"}'))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
    )

    assert result.parsed == _Draft(value="hello")
    assert result.refused is False
    assert result.input_tokens == 100
    assert result.output_tokens == 50


@pytest.mark.asyncio
async def test_refusal_via_finish_reason(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(finish_reason=types.FinishReason.SAFETY))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
    )

    assert result.refused is True
    assert result.parsed is None
    assert "SAFETY" in result.refusal_reason


@pytest.mark.asyncio
async def test_refusal_via_blocked_prompt_with_no_candidates(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(has_candidates=False, block_reason="BLOCKLIST"))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
    )

    assert result.refused is True
    assert "BLOCKLIST" in result.refusal_reason


@pytest.mark.asyncio
async def test_web_search_path_parses_raw_text_the_same_way(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(text='{"value": "from search"}'))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100, enable_web_search=True
    )

    assert result.refused is False
    assert result.parsed.value == "from search"


@pytest.mark.asyncio
async def test_strips_markdown_fences(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(text='```json\n{"value": "fenced"}\n```'))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
    )

    assert result.parsed.value == "fenced"


@pytest.mark.asyncio
async def test_malformed_text_raises_provider_error(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(text="not valid json"))

    provider = GeminiProvider(settings=_settings())
    with pytest.raises(AIProviderError, match="malformed"):
        await provider.generate_structured(
            system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
        )


@pytest.mark.asyncio
async def test_empty_response_with_no_text_raises_provider_error(monkeypatch):
    _install_fake_client(monkeypatch, response=_response(text=""))

    provider = GeminiProvider(settings=_settings())
    with pytest.raises(AIProviderError, match="empty response"):
        await provider.generate_structured(
            system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
        )


@pytest.mark.asyncio
async def test_rate_limit_retries_then_succeeds(monkeypatch):
    call_count = {"n": 0}

    class _FlakyModels:
        async def generate_content(self, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise errors.ClientError(429, {"error": {"message": "rate limited"}})
            return _response(text='{"value": "hello"}')

    monkeypatch.setattr("app.integrations.ai.gemini.genai.Client", lambda api_key: _FakeGenaiClient(_FlakyModels()))

    provider = GeminiProvider(settings=_settings())
    result = await provider.generate_structured(
        system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
    )

    assert result.parsed == _Draft(value="hello")
    assert call_count["n"] == 2


@pytest.mark.asyncio
async def test_non_rate_limit_client_error_is_not_retried(monkeypatch):
    fake_models = _install_fake_client(
        monkeypatch, exc=errors.ClientError(400, {"error": {"message": "bad request"}})
    )

    provider = GeminiProvider(settings=_settings())
    with pytest.raises(AIProviderError, match="client error"):
        await provider.generate_structured(
            system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
        )
    assert len(fake_models.calls) == 1


@pytest.mark.asyncio
async def test_server_error_exhausts_retries_then_raises(monkeypatch):
    _install_fake_client(monkeypatch, exc=errors.ServerError(500, {"error": {"message": "internal error"}}))

    provider = GeminiProvider(settings=_settings())
    with pytest.raises(AIProviderError, match="exhausted retries"):
        await provider.generate_structured(
            system_prompt="sys", user_prompt="user", response_schema=_Draft, max_tokens=100
        )
