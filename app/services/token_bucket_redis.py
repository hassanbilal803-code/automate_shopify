"""
Day 11: Redis-backed wiring for the pure token-bucket logic in
app/services/token_bucket.py. Mirrors how app/services/fraud_window.py
wires app/services/fraud.py's pure dedup logic to real Redis -- the
algorithm itself lives in one place (Python, unit-tested without Redis),
and this module is just the storage layer.

Uses an optimistic WATCH/MULTI transaction rather than reimplementing
the bucket math in a Lua script: that would duplicate the algorithm in
two languages for a throttle that only needs to be safe under a handful
of concurrent Celery workers, not web-scale request rates.
"""
from __future__ import annotations

import asyncio
import json
import random

from redis.asyncio import Redis
from redis.exceptions import WatchError

from app.services.token_bucket import TokenBucketState, refill_and_consume

# Under heavy contention on the same key (many workers racing the same
# bucket at once), a plain retry loop with no backoff just means every
# attempt collides with every other attempt again -- a small jittered
# sleep between retries spreads them out so the pack converges instead
# of live-locking.
_MAX_TRANSACTION_RETRIES = 30
_RETRY_BACKOFF_SECONDS = 0.005


def _serialize(state: TokenBucketState) -> str:
    return json.dumps({"tokens": state.tokens, "last_refill_at": state.last_refill_at})


def _deserialize(raw: str | None) -> TokenBucketState | None:
    if raw is None:
        return None
    data = json.loads(raw)
    return TokenBucketState(tokens=data["tokens"], last_refill_at=data["last_refill_at"])


async def try_consume(
    redis_client: Redis,
    key: str,
    *,
    capacity: int,
    refill_per_second: float,
    now: float,
    tokens_requested: float = 1.0,
    ttl_seconds: int = 3600,
) -> bool:
    """
    Atomically reads the bucket state stored at `key`, applies
    `refill_and_consume`, writes the result back, and returns whether
    the request was allowed. Safe under concurrent callers via
    optimistic locking: if another worker mutates `key` between our read
    and write, WATCH aborts the transaction and we retry from scratch
    with the now-current state.
    """
    for attempt in range(_MAX_TRANSACTION_RETRIES):
        async with redis_client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            raw = await pipe.get(key)
            state = _deserialize(raw)
            new_state, allowed = refill_and_consume(
                state,
                capacity=capacity,
                refill_per_second=refill_per_second,
                now=now,
                tokens_requested=tokens_requested,
            )
            pipe.multi()
            pipe.set(key, _serialize(new_state), ex=ttl_seconds)
            try:
                await pipe.execute()
                return allowed
            except WatchError:
                if attempt < _MAX_TRANSACTION_RETRIES - 1:
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS * random.uniform(0.5, 1.5))
                continue

    raise RuntimeError(f"token bucket transaction for key={key!r} did not converge after {_MAX_TRANSACTION_RETRIES} retries")
