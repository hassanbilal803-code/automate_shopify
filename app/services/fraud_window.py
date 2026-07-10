"""
Day 12: Redis-backed wiring for the pure fraud/dedup logic in
app/services/fraud.py. That module is deliberately I/O-free so the
Levenshtein/phone-normalization logic is unit-testable without Redis; this
module is the thin storage layer that gives it real "orders placed in the
last 10 minutes" data to compare against.

A Redis sorted set (score = order creation epoch seconds) is used instead of
a Postgres query because it needs to be both a write-heavy hot path (every
order write) and a short-window read (last 10 minutes only) -- a ZSET with
ZREMRANGEBYSCORE eviction is O(log N) for both, and never grows unbounded
the way a `created_at > now() - 10m` Postgres query over the full orders
table would as order volume scales.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from redis.asyncio import Redis

from app.services.fraud import (
    DEFAULT_DEDUP_WINDOW,
    OrderFingerprint,
    RiskTag,
    check_rto_blacklist,
    find_duplicate_order,
)

WINDOW_SECONDS = int(DEFAULT_DEDUP_WINDOW.total_seconds())


def _zset_key(market: str) -> str:
    return f"fraud:recent_orders:{market}"


def _serialize(fp: OrderFingerprint) -> str:
    return json.dumps(
        {
            "order_id": fp.order_id,
            "customer_phone": fp.customer_phone,
            "address_line": fp.address_line,
            "created_at": fp.created_at.isoformat(),
        }
    )


def _deserialize(raw: str) -> OrderFingerprint:
    data = json.loads(raw)
    return OrderFingerprint(
        order_id=data["order_id"],
        customer_phone=data["customer_phone"],
        address_line=data["address_line"],
        created_at=datetime.fromisoformat(data["created_at"]),
    )


async def check_and_record_order(
    redis_client: Redis,
    candidate: OrderFingerprint,
    *,
    market: str,
    blacklisted_phones: set[str],
) -> tuple[RiskTag, OrderFingerprint | None]:
    """
    Returns (risk_tag, duplicate_match_or_None). Always records the
    candidate into the rolling window before returning, so the *next*
    order checked against this one sees it -- including when this order
    itself is flagged, since a flagged order is still a real order for
    dedup purposes against whatever comes after it.
    """
    key = _zset_key(market)
    now_epoch = candidate.created_at.timestamp()

    await redis_client.zremrangebyscore(key, 0, now_epoch - WINDOW_SECONDS)

    raw_recent = await redis_client.zrange(key, 0, -1)
    recent_orders = [_deserialize(raw) for raw in raw_recent]

    duplicate = find_duplicate_order(candidate, recent_orders)
    blacklist_risk = check_rto_blacklist(candidate.customer_phone, blacklisted_phones)

    await redis_client.zadd(key, {_serialize(candidate): now_epoch})
    await redis_client.expire(key, WINDOW_SECONDS * 2)

    if duplicate is not None or blacklist_risk == RiskTag.HIGH_RISK_HOLD:
        return RiskTag.HIGH_RISK_HOLD, duplicate

    return RiskTag.CLEAR, None


async def remove_recorded_order(redis_client: Redis, candidate: OrderFingerprint, *, market: str) -> None:
    """
    Day 25 failover drill: compensating rollback for check_and_record_order.

    That function records `candidate` into the rolling window
    unconditionally, before the caller has actually persisted the order
    to Postgres. If that persistence then fails (e.g. Postgres becomes
    unreachable mid-request) and the caller lets the webhook return a
    retryable error, a retry of the *same* delivery would call
    check_and_record_order again with an identical fingerprint -- and
    match against its own prior, never-actually-persisted attempt,
    incorrectly flagging a legitimate single order as a duplicate. This
    removes the exact member `check_and_record_order` added, so a retry
    starts clean. Removing a member that was never added (e.g. the
    failure happened before check_and_record_order ran at all) is a
    harmless no-op.
    """
    key = _zset_key(market)
    await redis_client.zrem(key, _serialize(candidate))
