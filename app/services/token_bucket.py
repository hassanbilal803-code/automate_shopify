"""
Generic token-bucket rate limiter, pure logic (no I/O) -- same rationale
as every other services/ module here: testable without mocking Redis.
The Redis-backed wiring lives in app/services/token_bucket_redis.py,
mirroring how fraud.py's pure dedup logic is paired with the Redis
wiring in fraud_window.py.

Built for Day 11's inventory sync daemon (throttling calls to the
supplier API), but written generically enough to back any future
outbound-call throttle without duplicating the algorithm.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TokenBucketState:
    tokens: float
    last_refill_at: float  # unix timestamp (seconds)


def refill_and_consume(
    state: TokenBucketState | None,
    *,
    capacity: int,
    refill_per_second: float,
    now: float,
    tokens_requested: float = 1.0,
) -> tuple[TokenBucketState, bool]:
    """
    Standard token-bucket algorithm: refill tokens for the elapsed time
    since the last consume (capped at `capacity`), then attempt to
    consume `tokens_requested`. Returns the new state the caller must
    persist and whether the request is allowed.

    A `None` state (first call ever, e.g. a fresh Redis key with no
    prior entry) starts from a full bucket -- an idle daemon should be
    able to burst immediately rather than wait for the bucket to fill
    from empty.
    """
    if capacity <= 0:
        raise ValueError("capacity must be positive")
    if refill_per_second < 0:
        raise ValueError("refill_per_second cannot be negative")
    if tokens_requested <= 0:
        raise ValueError("tokens_requested must be positive")

    if state is None:
        current_tokens = float(capacity)
    else:
        elapsed = max(0.0, now - state.last_refill_at)
        current_tokens = min(float(capacity), state.tokens + elapsed * refill_per_second)

    if current_tokens >= tokens_requested:
        return TokenBucketState(tokens=current_tokens - tokens_requested, last_refill_at=now), True

    return TokenBucketState(tokens=current_tokens, last_refill_at=now), False
