"""Day 18: ad copy draft persistence."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ad_copy import AdCopy, AdCopyComplianceStatus


async def create_ad_copy(
    session: AsyncSession,
    *,
    product_id: int,
    headline: str,
    body: str,
    compliance_status: AdCopyComplianceStatus,
    rewrite_attempts: int,
    requires_full_review: bool = False,
) -> AdCopy:
    entry = AdCopy(
        product_id=product_id,
        headline=headline,
        body=body,
        compliance_status=compliance_status,
        rewrite_attempts=rewrite_attempts,
        requires_full_review=requires_full_review,
    )
    session.add(entry)
    await session.flush()
    return entry


async def get_by_product_id(session: AsyncSession, product_id: int) -> AdCopy | None:
    """
    Ordered by `id DESC`, not `created_at DESC`: Postgres's `now()` (what
    `server_default=func.now()` uses) returns the *transaction* start
    time, not per-statement time, so two rows created in the same
    transaction get an identical `created_at` -- the auto-increment id is
    the only column guaranteed to reflect insertion order in that case.
    """
    result = await session.execute(select(AdCopy).where(AdCopy.product_id == product_id).order_by(AdCopy.id.desc()))
    return result.scalars().first()


async def list_pending_review(session: AsyncSession, *, limit: int = 100) -> list[AdCopy]:
    """
    Two distinct reasons an ad copy draft needs a human, both covered
    here: (1) regulated-category product/production-bar review
    (`requires_full_review`, regardless of whether it already passed the
    automated keyword filter), and (2) `NEEDS_REVIEW` -- the filter
    itself rejected it after exhausting rewrite attempts, per the
    model's own docstring ("a human must write this one"). Found and
    added in the same pass: the regulated-category half was this
    session's original fix, but a `NEEDS_REVIEW` row (any product,
    regulated or not) had zero visibility anywhere even after that fix
    -- same "derive pending-ness from a flag + a null timestamp, not a
    second status value" shape as product_repo.list_pending_review,
    just two flags this time instead of one.
    """
    stmt = (
        select(AdCopy)
        .where(
            AdCopy.reviewed_at.is_(None),
            (AdCopy.requires_full_review.is_(True)) | (AdCopy.compliance_status == AdCopyComplianceStatus.NEEDS_REVIEW),
        )
        .order_by(AdCopy.id)
        .limit(limit)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def mark_reviewed(session: AsyncSession, ad_copy: AdCopy) -> None:
    ad_copy.reviewed_at = datetime.now(timezone.utc).isoformat()
    await session.flush()


async def rewrite_and_mark_reviewed(
    session: AsyncSession, ad_copy: AdCopy, *, headline: str, body: str, compliance_status: AdCopyComplianceStatus
) -> None:
    """
    The `NEEDS_REVIEW` resolution path: a human writes replacement copy
    (the caller -- scripts/approve_ad_copy.py -- re-checks it against
    the same keyword filter before calling this, so `compliance_status`
    here reflects that real recheck, not a blind override).
    """
    ad_copy.headline = headline
    ad_copy.body = body
    ad_copy.compliance_status = compliance_status
    ad_copy.reviewed_at = datetime.now(timezone.utc).isoformat()
    await session.flush()
