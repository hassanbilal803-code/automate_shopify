"""Day 30 [HARDENING]: read-only aggregation queries backing the business-ops dashboard -- see app/services/dashboard.py."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guardrail_alert import GuardrailAlert
from app.models.order import Order
from app.models.product import Product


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


async def count_recent_discovered_products_by_origin(session: AsyncSession, *, since: datetime) -> dict[str, int]:
    """
    Module 1 (autonomous product discovery): counts *accepted* candidates
    only -- a rejected or below-threshold candidate never becomes a
    Product row (see app.tasks.product_discovery_tasks), so it isn't
    counted here or anywhere durable. Reported honestly as "accepted"
    in the dashboard, not "seen", rather than fabricating a seen/rejected
    breakdown this phase doesn't actually track -- see
    app.services.dashboard.build_dashboard_snapshot's Metric convention
    for the same "don't have it, say so" treatment applied elsewhere.
    """
    stmt = (
        select(Product.origin, func.count())
        .where(Product.origin.like("discovery:%"), Product.created_at >= since)
        .group_by(Product.origin)
    )
    result = await session.execute(stmt)
    return {origin: count for origin, count in result.all()}
