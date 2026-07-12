"""
Day 8 [CRITICAL]: hard daily spend cap on AI provider calls with automatic
halt. Provider-agnostic by design -- every AIProvider (currently just
Gemini; see app/integrations/ai/) draws from the same one limiter, so
switching or adding a backend never means inventing a second cap.

Tracked in Redis as a single INCRBYFLOAT counter keyed by UTC date, so the
cap is enforced across every worker process without a shared DB write per
call. The counter's own TTL (36h) is just cleanup -- the cap check always
keys on *today's* UTC date, so a stale key from a prior day is simply a
different key, never read.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from redis.asyncio import Redis

from app.core.config import Settings
from app.models.guardrail_alert import AlertSeverity
from app.services.alerting import record_guardrail_alert
from app.services.guardrails import should_halt_for_spend_cap

SPEND_KEY_TTL_SECONDS = 36 * 60 * 60


class AISpendCapExceeded(Exception):
    """Raised instead of calling the AI provider once today's accumulated spend hits the cap."""

    def __init__(self, spend_so_far: Decimal, cap: Decimal):
        self.spend_so_far = spend_so_far
        self.cap = cap
        super().__init__(f"AI daily spend cap exceeded: ${spend_so_far} >= ${cap}")


def _today_key() -> str:
    return f"ai:spend:{datetime.now(timezone.utc).date().isoformat()}"


async def get_today_spend(redis_client: Redis) -> Decimal:
    raw = await redis_client.get(_today_key())
    return Decimal(raw) if raw else Decimal("0")


async def assert_within_spend_cap(redis_client: Redis, settings: Settings) -> None:
    """Call before every AI provider request. Raises AISpendCapExceeded instead of proceeding."""
    cap = Decimal(str(settings.ai_daily_spend_cap_usd))
    spend_so_far = await get_today_spend(redis_client)
    if should_halt_for_spend_cap(spend_so_far, daily_cap=cap):
        # Day 26 [HARDENING]: no DB session available at this call site
        # (called from app.ai.enrichment_client/ad_copy_client before
        # any session exists) -- still gets the structured CRITICAL log,
        # just not the durable row. See app/services/alerting.py.
        await record_guardrail_alert(
            name="ai_daily_spend_cap",
            severity=AlertSeverity.CRITICAL,
            message=f"AI daily spend cap exceeded: ${spend_so_far} >= ${cap}",
            spend_so_far=str(spend_so_far),
            cap=str(cap),
        )
        raise AISpendCapExceeded(spend_so_far, cap)


def estimate_cost_usd(
    *, input_tokens: int, output_tokens: int, settings: Settings
) -> Decimal:
    input_cost = Decimal(input_tokens) * Decimal(str(settings.ai_input_price_per_mtok_usd)) / Decimal(1_000_000)
    output_cost = (
        Decimal(output_tokens) * Decimal(str(settings.ai_output_price_per_mtok_usd)) / Decimal(1_000_000)
    )
    return input_cost + output_cost


async def record_spend(redis_client: Redis, amount_usd: Decimal) -> None:
    key = _today_key()
    await redis_client.incrbyfloat(key, float(amount_usd))
    await redis_client.expire(key, SPEND_KEY_TTL_SECONDS)
