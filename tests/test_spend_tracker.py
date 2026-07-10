from decimal import Decimal

import pytest

from app.ai.spend_tracker import (
    ClaudeSpendCapExceeded,
    assert_within_spend_cap,
    estimate_cost_usd,
    get_today_spend,
    record_spend,
)
from app.core.config import Settings


class _FakeRedis:
    """Minimal in-memory stand-in for the handful of redis.asyncio.Redis methods spend_tracker uses."""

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


def _settings(**overrides) -> Settings:
    defaults = dict(
        DATABASE_URL="postgresql+asyncpg://u:p@localhost/db",
        REDIS_URL="redis://localhost:6379/0",
        CLAUDE_DAILY_SPEND_CAP_USD=10.0,
        CLAUDE_INPUT_PRICE_PER_MTOK_USD=3.0,
        CLAUDE_OUTPUT_PRICE_PER_MTOK_USD=15.0,
    )
    defaults.update(overrides)
    return Settings(**defaults)


class TestEstimateCost:
    def test_estimate_matches_pricing_formula(self):
        settings = _settings()
        cost = estimate_cost_usd(input_tokens=1_000_000, output_tokens=1_000_000, settings=settings)
        assert cost == Decimal("18")

    def test_zero_tokens_zero_cost(self):
        settings = _settings()
        assert estimate_cost_usd(input_tokens=0, output_tokens=0, settings=settings) == Decimal("0")


class TestSpendCap:
    @pytest.mark.asyncio
    async def test_no_spend_yet_passes(self):
        redis_client = _FakeRedis()
        await assert_within_spend_cap(redis_client, _settings())

    @pytest.mark.asyncio
    async def test_spend_under_cap_passes(self):
        redis_client = _FakeRedis()
        await record_spend(redis_client, Decimal("5"))
        await assert_within_spend_cap(redis_client, _settings(CLAUDE_DAILY_SPEND_CAP_USD=10.0))

    @pytest.mark.asyncio
    async def test_spend_at_or_over_cap_raises(self):
        redis_client = _FakeRedis()
        await record_spend(redis_client, Decimal("10"))
        with pytest.raises(ClaudeSpendCapExceeded):
            await assert_within_spend_cap(redis_client, _settings(CLAUDE_DAILY_SPEND_CAP_USD=10.0))

    @pytest.mark.asyncio
    async def test_spend_cap_breach_emits_critical_guardrail_alert(self, caplog):
        import logging

        redis_client = _FakeRedis()
        await record_spend(redis_client, Decimal("10"))

        with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
            with pytest.raises(ClaudeSpendCapExceeded):
                await assert_within_spend_cap(redis_client, _settings(CLAUDE_DAILY_SPEND_CAP_USD=10.0))

        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.CRITICAL
        assert "claude_daily_spend_cap" in caplog.records[0].message

    @pytest.mark.asyncio
    async def test_record_spend_accumulates(self):
        redis_client = _FakeRedis()
        await record_spend(redis_client, Decimal("1.5"))
        await record_spend(redis_client, Decimal("2.5"))
        assert await get_today_spend(redis_client) == Decimal("4.0")
