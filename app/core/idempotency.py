"""
Redis-backed idempotency guard (Day 7).

Shopify retries webhooks on anything short of a 200 response, and can
also fire the same topic twice for a single mutation. We key on the
X-Shopify-Webhook-Id header (a UUID Shopify guarantees is unique per
delivery, including retries of the *same* delivery) with a 24-hour TTL,
matching the roadmap's dedup window. A second delivery within the window
is dropped before any business logic runs.
"""
from __future__ import annotations

from redis.asyncio import Redis

IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60


async def claim_webhook_delivery(redis_client: Redis, webhook_id: str, *, namespace: str) -> bool:
    """
    Returns True if this delivery has NOT been seen before (caller should
    process it), False if it's a duplicate (caller should short-circuit
    with a 200 and do nothing — Shopify treats non-2xx as "retry me").
    """
    key = f"idempotency:{namespace}:{webhook_id}"
    # NX=only set if not already present; this makes the check-and-set
    # atomic, so two concurrent deliveries of the same webhook_id can't
    # both slip through the check before either sets the key.
    was_set = await redis_client.set(key, "1", nx=True, ex=IDEMPOTENCY_TTL_SECONDS)
    return bool(was_set)


async def release_webhook_delivery(redis_client: Redis, webhook_id: str, *, namespace: str) -> None:
    """
    Day 25 failover drill: releases a previously-claimed delivery so a
    legitimate Shopify retry isn't silently dropped as a duplicate.

    Without this, a delivery that fails to process *after* being claimed
    here but *before* its result is durably committed (e.g. Postgres
    becomes unreachable mid-request) leaves the idempotency key set for
    its full 24h TTL even though nothing was actually processed --
    Shopify's retry of that exact delivery then gets silently swallowed
    as "duplicate_ignored", permanently losing the product/order once
    Shopify's own retry window elapses. Callers should release the claim
    on any failure between claiming and committing.
    """
    key = f"idempotency:{namespace}:{webhook_id}"
    await redis_client.delete(key)
