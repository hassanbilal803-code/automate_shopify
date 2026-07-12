"""
Google Gemini (Google AI Studio) implementation of AIProvider, built on the
official `google-genai` SDK.

Structured output: Gemini's `response_schema` + `response_mime_type=
"application/json"` parses directly into the given Pydantic model
(`response.parsed`), the same "narrow structured-output contract" shape
Anthropic's `client.messages.parse(output_format=...)` gave the callers in
app/ai/ -- nothing about the *caller* side of that contract changes.

Refusal: Gemini has no single `stop_reason == "refusal"` field like
Anthropic -- a blocked/refused generation instead shows up as a candidate
`finish_reason` other than STOP/MAX_TOKENS (SAFETY, PROHIBITED_CONTENT,
RECITATION, BLOCKLIST, SPII, ...), or as an empty `candidates` list with a
`prompt_feedback` block reason for a prompt blocked before generation even
started. Both are normalized into the same `AIGenerationResult.refused`
signal every caller already checks.

Retry: unlike the Anthropic clients this replaces (which never retried a
rate limit, only let it propagate as a permanent-looking error), 429s are
retried via the same `retry_with_backoff`/`RetryableError` helper every
other outbound client in this codebase uses (app/core/retry.py) -- a real
improvement, not just parity, since Google AI Studio's free tier has
tighter per-minute rate limits than a paid Anthropic account did.

Web-search grounding (used only by WebTrendSearchProvider): Gemini's
`google_search` grounding tool and `response_schema`-based structured
output cannot reliably be requested in the same call (a real, documented
API constraint, not an oversight) -- when `enable_web_search=True`, this
falls back to asking for strict JSON via the system prompt (embedding the
schema) and validating the raw text response against `response_schema`
manually, per this migration's requirement to "prompt for strict JSON and
validate it before continuing" when structured-output mode isn't usable.
"""
from __future__ import annotations

import json
import logging

import httpx
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.retry import RetryableError, retry_with_backoff
from app.integrations.ai.base import AIGenerationResult, AIProvider, AIProviderError

logger = logging.getLogger("ai.gemini")

_REFUSAL_FINISH_REASONS = {
    types.FinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.RECITATION,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.SPII,
    types.FinishReason.LANGUAGE,
    types.FinishReason.IMAGE_SAFETY,
    types.FinishReason.IMAGE_PROHIBITED_CONTENT,
    types.FinishReason.IMAGE_RECITATION,
}


class GeminiProvider(AIProvider):
    def __init__(self, *, settings: Settings):
        if not settings.gemini_api_key:
            raise AIProviderError("GEMINI_API_KEY is not configured")
        self._settings = settings
        self._client = genai.Client(api_key=settings.gemini_api_key)

    def _build_config(
        self, *, system_prompt: str, response_schema: type[BaseModel], max_tokens: int, enable_web_search: bool
    ) -> types.GenerateContentConfig:
        if enable_web_search:
            # See module docstring: response_schema + google_search grounding
            # isn't a reliably combinable request, so structured output is
            # requested via prompt instead of response_schema here.
            schema_instruction = (
                f"{system_prompt}\n\n"
                "Respond with ONLY a single valid JSON object matching this "
                "JSON Schema exactly -- no markdown code fences, no "
                "commentary before or after it:\n"
                f"{json.dumps(response_schema.model_json_schema())}"
            )
            # Thinking left at its default (unlike the branch below) -- the
            # search/discovery task benefits from actual reasoning about
            # what it found, same as this call's Anthropic-era
            # `thinking={"type": "adaptive"}".
            return types.GenerateContentConfig(
                system_instruction=schema_instruction,
                max_output_tokens=max_tokens,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            )

        # `response_schema` only accepts Gemini's restricted OpenAPI-3.0
        # subset (no `additionalProperties`, among other gaps) -- a Pydantic
        # model with `extra="forbid"` (every draft schema in app/ai/ sets
        # this) emits `additionalProperties: false` in model_json_schema(),
        # which Gemini's API rejects outright with a 400 (confirmed live:
        # "Unknown name additional_properties ... Cannot find field").
        # `response_json_schema` is the separate field that accepts full,
        # unrestricted JSON Schema instead -- real Pydantic-side validation
        # (response_schema.model_validate_json(...) below, or Gemini SDK's
        # own .parsed construction) still enforces extra="forbid" once a
        # response comes back, so nothing about the schema's real
        # enforcement is lost by not sending this particular keyword to
        # Gemini itself.
        # `thinking_budget=0` disables Gemini's extended-reasoning mode --
        # confirmed live this session as a real, not hypothetical, need:
        # left at its default, a short structured draft (e.g. a 2-field ad
        # headline/body) burned the entire `max_output_tokens` budget on
        # internal reasoning before writing any real output, truncating the
        # JSON mid-string (`'{\n  "headline":'`, a genuine
        # ValidationError, not a flaky one-off). Same "disabled" intent as
        # this call's Anthropic-era `thinking={"type": "disabled"}` --
        # every caller here wants a short, direct structured answer, not
        # visible reasoning.
        return types.GenerateContentConfig(
            system_instruction=system_prompt,
            max_output_tokens=max_tokens,
            response_mime_type="application/json",
            response_json_schema=response_schema.model_json_schema(),
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        )

    @staticmethod
    def _refusal_reason(response: types.GenerateContentResponse) -> str | None:
        if not response.candidates:
            feedback = response.prompt_feedback
            block_reason = feedback.block_reason if feedback else None
            return f"prompt blocked (block_reason={block_reason})" if block_reason else "no candidates returned"

        finish_reason = response.candidates[0].finish_reason
        if finish_reason in _REFUSAL_FINISH_REASONS:
            return str(finish_reason)
        return None

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[BaseModel],
        max_tokens: int,
        enable_web_search: bool = False,
    ) -> AIGenerationResult:
        config = self._build_config(
            system_prompt=system_prompt,
            response_schema=response_schema,
            max_tokens=max_tokens,
            enable_web_search=enable_web_search,
        )

        async def _attempt() -> types.GenerateContentResponse:
            try:
                return await self._client.aio.models.generate_content(
                    model=self._settings.gemini_model,
                    contents=user_prompt,
                    config=config,
                )
            except errors.ClientError as exc:
                if exc.code == 429:
                    raise RetryableError(f"gemini: rate limited: {exc.message}") from exc
                raise AIProviderError(f"gemini: client error ({exc.code}): {exc.message}") from exc
            except errors.ServerError as exc:
                raise RetryableError(f"gemini: server error ({exc.code}): {exc.message}") from exc
            except errors.APIError as exc:
                raise AIProviderError(f"gemini: API error ({exc.code}): {exc.message}") from exc
            except httpx.ConnectError as exc:
                raise RetryableError(f"gemini: connection error: {exc}") from exc
            except httpx.TimeoutException as exc:
                raise RetryableError(f"gemini: timeout: {exc}") from exc

        try:
            response = await retry_with_backoff(_attempt, operation_name="gemini_generate_content")
        except RetryableError as exc:
            raise AIProviderError(f"gemini: exhausted retries: {exc}") from exc

        usage = response.usage_metadata
        input_tokens = (usage.prompt_token_count if usage else None) or 0
        output_tokens = (usage.candidates_token_count if usage else None) or 0

        refusal_reason = self._refusal_reason(response)
        if refusal_reason is not None:
            logger.warning("gemini refused request: %s", refusal_reason)
            return AIGenerationResult(
                parsed=None,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                refused=True,
                refusal_reason=refusal_reason,
            )

        # `.parsed` is deliberately never used: it's only auto-populated when
        # `response_schema` (a Python type) was sent, and `_build_config`
        # above always sends `response_json_schema` (a plain dict) instead --
        # see that method's docstring for why. Every successful call is
        # validated here, manually, against the real `response_schema`
        # Pydantic class, per this migration's "prompt for strict JSON and
        # validate it before continuing" requirement -- confirmed live this
        # session: trusting `.parsed` here previously returned an object
        # that silently was NOT an instance of the caller's draft schema.
        if not response.text:
            raise AIProviderError("gemini: empty response with no text")
        try:
            parsed = response_schema.model_validate_json(_strip_json_fences(response.text))
        except (ValidationError, ValueError) as exc:
            raise AIProviderError(f"gemini: malformed structured output: {exc}") from exc

        return AIGenerationResult(
            parsed=parsed,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            refused=False,
            refusal_reason=None,
        )


def _strip_json_fences(text: str) -> str:
    """Gemini's prompted-JSON path (no response_mime_type) occasionally wraps output in ```json ... ``` anyway."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[-1]
        if stripped.endswith("```"):
            stripped = stripped.rsplit("```", 1)[0]
    return stripped.strip()
