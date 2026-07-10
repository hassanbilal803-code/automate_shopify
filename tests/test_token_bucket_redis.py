"""
Integration tests for app/services/token_bucket_redis.py against a real
Redis. Self-skips if no live Redis is reachable, same convention as
tests/test_repositories.py and tests/test_stress_domestic_gateway.py.
"""
from __future__ import annotations

import time
import uuid

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.services.token_bucket_redis import try_consume

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6379/0"


@pytest_asyncio.fixture
async def redis_client():
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:
        pytest.skip(f"no live Redis reachable at {REDIS_URL}: {exc}")

    yield client

    await client.aclose()


def _key() -> str:
    return f"test:token_bucket:{uuid.uuid4().hex}"


async def test_fresh_key_starts_full_and_allows(redis_client):
    key = _key()
    try:
        allowed = await try_consume(redis_client, key, capacity=3, refill_per_second=1.0, now=time.time())
        assert allowed is True
    finally:
        await redis_client.delete(key)


async def test_exhausting_capacity_denies_further_calls(redis_client):
    key = _key()
    try:
        now = time.time()
        assert await try_consume(redis_client, key, capacity=2, refill_per_second=0.0, now=now) is True
        assert await try_consume(redis_client, key, capacity=2, refill_per_second=0.0, now=now) is True
        assert await try_consume(redis_client, key, capacity=2, refill_per_second=0.0, now=now) is False
    finally:
        await redis_client.delete(key)


async def test_state_persists_and_refills_across_calls(redis_client):
    key = _key()
    try:
        now = time.time()
        assert await try_consume(redis_client, key, capacity=1, refill_per_second=100.0, now=now) is True
        assert await try_consume(redis_client, key, capacity=1, refill_per_second=100.0, now=now) is False

        later = now + 1.0  # 100 tokens/sec * 1s >> capacity, bucket should be full again
        assert await try_consume(redis_client, key, capacity=1, refill_per_second=100.0, now=later) is True
    finally:
        await redis_client.delete(key)


async def test_concurrent_calls_never_allow_more_than_capacity(redis_client):
    import asyncio

    key = _key()
    try:
        now = time.time()
        results = await asyncio.gather(
            *[
                try_consume(redis_client, key, capacity=5, refill_per_second=0.0, now=now)
                for _ in range(20)
            ]
        )
        assert sum(1 for allowed in results if allowed) == 5
    finally:
        await redis_client.delete(key)
