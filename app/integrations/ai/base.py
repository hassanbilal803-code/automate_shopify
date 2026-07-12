"""
Provider-agnostic AI abstraction. Every AI-driven feature in this codebase
(product enrichment, ad copy, WhatsApp conversation replies, web-search
product discovery) needs exactly one capability: "generate structured JSON
matching this Pydantic schema from this system/user prompt, optionally
grounded in a live web search, and tell me what it cost and whether it was
refused." `AIProvider` is that one capability, nothing more -- callers in
app/ai/ and app/integrations/trend_providers.py depend on this interface,
never on a specific vendor SDK, so swapping the backend (this migration:
Anthropic Claude -> Google Gemini) never requires touching business logic,
and adding a further provider (OpenAI, Groq, Mistral, Ollama, ...) only
means adding one new module here plus one branch in `get_ai_provider`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from pydantic import BaseModel

from app.core.config import Settings


class AIProviderError(Exception):
    """Non-retryable failure talking to the AI provider (bad config, malformed response, exhausted retries)."""


@dataclass(frozen=True)
class AIGenerationResult:
    """
    `parsed` is `None` only when `refused` is `True` -- callers must check
    `refused` before touching `parsed`, same discipline the old
    `response.stop_reason == "refusal"` check enforced.
    """

    parsed: BaseModel | None
    input_tokens: int
    output_tokens: int
    refused: bool
    refusal_reason: str | None


class AIProvider(ABC):
    @abstractmethod
    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[BaseModel],
        max_tokens: int,
        enable_web_search: bool = False,
    ) -> AIGenerationResult: ...


def get_ai_provider(settings: Settings) -> AIProvider:
    """
    The one place a caller asks "give me the configured AI provider" --
    currently always Gemini. A future second provider is a new `if`
    branch here (e.g. keyed off an `AI_PROVIDER` setting), never a change
    to any caller in app/ai/ or app/integrations/trend_providers.py.
    """
    from app.integrations.ai.gemini import GeminiProvider

    return GeminiProvider(settings=settings)
