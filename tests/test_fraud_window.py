from datetime import datetime, timedelta, timezone

import pytest

from app.services.fraud import OrderFingerprint, RiskTag
from app.services.fraud_window import check_and_record_order


class _FakeRedis:
    """
    In-memory stand-in for the sorted-set operations fraud_window.py uses.
    Sorted sets are stored as {key: {member: score}}, matching just enough
    of the real Redis ZSET semantics (ZADD/ZRANGE/ZREMRANGEBYSCORE) for
    this module's usage pattern.
    """

    def __init__(self):
        self._zsets: dict[str, dict[str, float]] = {}

    async def zremrangebyscore(self, key, min_score, max_score):
        zset = self._zsets.get(key, {})
        to_remove = [member for member, score in zset.items() if min_score <= score <= max_score]
        for member in to_remove:
            del zset[member]

    async def zrange(self, key, start, end):
        zset = self._zsets.get(key, {})
        ordered = sorted(zset.items(), key=lambda kv: kv[1])
        return [member for member, _ in ordered]

    async def zadd(self, key, mapping):
        self._zsets.setdefault(key, {}).update(mapping)

    async def expire(self, key, ttl):
        pass


def _fingerprint(order_id, phone, address, minutes_ago=0):
    return OrderFingerprint(
        order_id=order_id,
        customer_phone=phone,
        address_line=address,
        created_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc) - timedelta(minutes=minutes_ago),
    )


class TestCheckAndRecordOrder:
    @pytest.mark.asyncio
    async def test_first_order_is_clear(self):
        redis_client = _FakeRedis()
        candidate = _fingerprint("order-1", "03001234567", "House 1 Street A")
        risk, duplicate = await check_and_record_order(
            redis_client, candidate, market="pakistan_domestic", blacklisted_phones=set()
        )
        assert risk == RiskTag.CLEAR
        assert duplicate is None

    @pytest.mark.asyncio
    async def test_same_phone_within_window_flagged_duplicate(self):
        redis_client = _FakeRedis()
        first = _fingerprint("order-1", "03001234567", "unrelated address", minutes_ago=5)
        await check_and_record_order(redis_client, first, market="pakistan_domestic", blacklisted_phones=set())

        second = _fingerprint("order-2", "03001234567", "totally different address text")
        risk, duplicate = await check_and_record_order(
            redis_client, second, market="pakistan_domestic", blacklisted_phones=set()
        )
        assert risk == RiskTag.HIGH_RISK_HOLD
        assert duplicate is not None
        assert duplicate.order_id == "order-1"

    @pytest.mark.asyncio
    async def test_outside_window_not_flagged(self):
        redis_client = _FakeRedis()
        first = _fingerprint("order-1", "03001234567", "same address", minutes_ago=20)
        await check_and_record_order(redis_client, first, market="pakistan_domestic", blacklisted_phones=set())

        second = _fingerprint("order-2", "03001234567", "same address")
        risk, duplicate = await check_and_record_order(
            redis_client, second, market="pakistan_domestic", blacklisted_phones=set()
        )
        assert risk == RiskTag.CLEAR
        assert duplicate is None

    @pytest.mark.asyncio
    async def test_blacklisted_phone_flagged_even_without_duplicate(self):
        redis_client = _FakeRedis()
        candidate = _fingerprint("order-1", "03001234567", "House 1 Street A")
        risk, duplicate = await check_and_record_order(
            redis_client, candidate, market="pakistan_domestic", blacklisted_phones={"03001234567"}
        )
        assert risk == RiskTag.HIGH_RISK_HOLD
        assert duplicate is None

    @pytest.mark.asyncio
    async def test_markets_are_isolated(self):
        redis_client = _FakeRedis()
        first = _fingerprint("order-1", "03001234567", "same address", minutes_ago=1)
        await check_and_record_order(redis_client, first, market="pakistan_domestic", blacklisted_phones=set())

        second = _fingerprint("order-2", "03001234567", "same address")
        risk, duplicate = await check_and_record_order(
            redis_client, second, market="international", blacklisted_phones=set()
        )
        assert risk == RiskTag.CLEAR
        assert duplicate is None
