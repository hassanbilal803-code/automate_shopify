"""Day 30 [HARDENING]: read-only aggregation queries backing the business-ops dashboard -- see app/services/dashboard.py."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guardrail_alert import GuardrailAlert
from app.models.order import Order


async def count_orders_by_status(session: AsyncSession) -> dict[str, int]:
    stmt = select(Order.status, func.count()).group_by(Order.status)
    result = await session.execute(stmt)
    return {status.value: count for status, count in result.all()}


async def count_recent_alerts_by_severity(session: AsyncSession, *, since: datetime) -> dict[str, int]:
    stmt = (
        select(GuardrailAlert.severity, func.count())
        .where(GuardrailAlert.created_at >= since)
        .group_by(GuardrailAlert.severity)
    )
    result = await session.execute(stmt)
    return {severity.value: count for severity, count in result.all()}
