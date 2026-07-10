"""Day 12: persistent RTO-linked phone blacklist backing check_rto_blacklist()."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.blacklist import RTOBlacklistEntry
from app.services.fraud import normalize_pakistani_phone


async def get_all_normalized_phones(session: AsyncSession) -> set[str]:
    """
    Loaded in full rather than queried per-phone: the blacklist is small
    (RTO-flagged numbers, not the whole customer base) and check_rto_blacklist()
    is a pure in-memory set lookup by design (see app/services/fraud.py) so
    it stays unit-testable without a DB. Callers on the hot path should
    cache this per-request rather than re-querying per order.
    """
    result = await session.execute(select(RTOBlacklistEntry.normalized_phone))
    return set(result.scalars().all())


async def add_or_increment(session: AsyncSession, *, phone: str, reason: str) -> RTOBlacklistEntry:
    """Day 24: called when an order comes back RTO -- first hit creates the entry, repeats increment rto_count."""
    normalized = normalize_pakistani_phone(phone)
    result = await session.execute(
        select(RTOBlacklistEntry).where(RTOBlacklistEntry.normalized_phone == normalized)
    )
    entry = result.scalar_one_or_none()
    if entry is None:
        entry = RTOBlacklistEntry(normalized_phone=normalized, reason=reason, rto_count=1)
        session.add(entry)
    else:
        entry.rto_count += 1
        entry.reason = reason
    await session.flush()
    return entry
