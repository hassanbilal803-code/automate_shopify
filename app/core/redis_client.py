"""
Shared async Redis connection. Backs idempotency (Day 7), rate-limit
token buckets (Day 2/11), and the 10-minute fraud dedup window (Day 12).
"""
from __future__ import annotations

from functools import lru_cache

import redis.asyncio as redis

from app.core.config import get_settings


@lru_cache
def get_redis() -> redis.Redis:
    settings = get_settings()
    return redis.from_url(settings.redis_url, decode_responses=True)
