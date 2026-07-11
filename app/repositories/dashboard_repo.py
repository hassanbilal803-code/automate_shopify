"""Day 30 [HARDENING]: read-only aggregation queries backing the business-ops dashboard -- see app/services/dashboard.py."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ad_copy import AdCopy, AdCopyComplianceStatus
from app.models.guardrail_alert import GuardrailAlert
from app.models.order import Order
from app.models.order_line_item import OrderLineItem
from app.models.product import Product, ProductStatus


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


async def count_supplier_order_line_items_by_state(session: AsyncSession, *, since: datetime) -> dict[str, int]:
    """
    Module 6 extension (supplier order automation): buckets order line
    items touched by supplier automation in the given window into
    placed/tracked/failed. Scoped on `updated_at` (not `created_at`,
    which is when the *order* was placed, not when supplier automation
    touched the line item) -- every write this feature makes
    (apply_supplier_order/apply_tracking/mark_supplier_order_failed)
    updates `updated_at` via TimestampMixin, so this naturally reflects
    recent supplier-automation activity, not all-time totals.
    """
    stmt = select(
        func.count(OrderLineItem.id).filter(OrderLineItem.supplier_order_id.is_not(None)),
        func.count(OrderLineItem.id).filter(OrderLineItem.tracking_number.is_not(None)),
        func.count(OrderLineItem.id).filter(OrderLineItem.supplier_order_error.is_not(None)),
    ).where(OrderLineItem.updated_at >= since)
    result = await session.execute(stmt)
    placed, tracked, failed = result.one()
    return {"placed": placed, "tracked": tracked, "failed": failed}


async def count_enrichment_failed_products(session: AsyncSession) -> int:
    """Day 8: products that permanently failed AI enrichment/publish -- a real 'failed job' a human should investigate."""
    stmt = select(func.count()).select_from(Product).where(Product.status == ProductStatus.ENRICHMENT_FAILED)
    result = await session.execute(stmt)
    return result.scalar_one()


async def count_supplier_order_failures(session: AsyncSession) -> int:
    """Module 6 extension: current total of line items with an unresolved supplier-order-placement error -- an all-time backlog count, not a windowed one, since a failure here needs action until it's fixed, however old."""
    stmt = select(func.count()).select_from(OrderLineItem).where(OrderLineItem.supplier_order_error.is_not(None))
    result = await session.execute(stmt)
    return result.scalar_one()


async def count_pending_review_products(session: AsyncSession) -> int:
    """Day 8: products held in DRAFT awaiting a human review decision -- regulated-category gate or sampling gate."""
    stmt = select(func.count()).select_from(Product).where(Product.status == ProductStatus.DRAFT)
    result = await session.execute(stmt)
    return result.scalar_one()


async def count_pending_review_ad_copy(session: AsyncSession) -> int:
    """Day 18: mirrors count_pending_review_products for ad copy -- same two reasons ad_copy_repo.list_pending_review checks."""
    stmt = select(func.count()).select_from(AdCopy).where(
        AdCopy.reviewed_at.is_(None),
        (AdCopy.requires_full_review.is_(True)) | (AdCopy.compliance_status == AdCopyComplianceStatus.NEEDS_REVIEW),
    )
    result = await session.execute(stmt)
    return result.scalar_one()
