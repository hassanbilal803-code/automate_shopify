"""Day 26 [HARDENING]: guardrail alert persistence -- see app/services/alerting.py."""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guardrail_alert import AlertSeverity, GuardrailAlert


async def create_alert(
    session: AsyncSession,
    *,
    name: str,
    severity: AlertSeverity,
    message: str,
    context: dict[str, Any],
) -> GuardrailAlert:
    entry = GuardrailAlert(name=name, severity=severity, message=message, context=context)
    session.add(entry)
    await session.flush()
    return entry


async def list_recent(session: AsyncSession, *, limit: int = 100) -> list[GuardrailAlert]:
    """
    Day 30 seed: newest-first feed of fired alerts for a future business-
    ops dashboard. Ordered by `id DESC`, not `created_at DESC` -- see
    ad_copy_repo.get_by_product_id's docstring for why (Postgres `now()`
    is transaction time, not per-statement time).
    """
    result = await session.execute(select(GuardrailAlert).order_by(GuardrailAlert.id.desc()).limit(limit))
    return list(result.scalars().all())
