"""
Day 18: generated ad headline/body drafts, gated by the restricted-terms
compliance filter *and* (for regulated categories) a human review step
before Day 19 can use them.
"""
from __future__ import annotations

import enum

from sqlalchemy import Enum as SAEnum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values


class AdCopyComplianceStatus(str, enum.Enum):
    COMPLIANT = "compliant"  # passed the restricted-terms filter (see requires_full_review below for the other gate)
    NEEDS_REVIEW = "needs_review"  # exhausted rewrite attempts still violating -- a human must write this one


class AdCopy(TimestampMixin, Base):
    __tablename__ = "ad_copy"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)

    headline: Mapped[str] = mapped_column(Text())
    body: Mapped[str] = mapped_column(Text())

    compliance_status: Mapped[AdCopyComplianceStatus] = mapped_column(
        SAEnum(AdCopyComplianceStatus, name="ad_copy_compliance_status", values_callable=enum_values)
    )
    # How many AI-provider rewrite attempts it took to reach compliance (0 if
    # the first draft already passed) -- capped by
    # settings.ad_copy_max_rewrite_attempts in the orchestration task.
    rewrite_attempts: Mapped[int] = mapped_column(default=0)

    # CLAUDE.md's production bar: "every AI-generated customer-facing
    # text passes a moderation/review step before going live -- no direct
    # LLM-to-storefront path in regulated categories." `compliance_status`
    # above is purely the automated keyword filter's verdict -- it says
    # nothing about whether a human has actually looked at this copy, so
    # a regulated-category product's ad copy could reach COMPLIANT
    # ("ready for Day 19 to use") without ever having a human review it.
    # Mirrors Product.requires_full_review/reviewed_at exactly: set from
    # the product's own flag at creation time, cleared only by
    # ad_copy_repo.mark_reviewed. Whatever eventually reads "is this ad
    # copy actually ready to run" must check both compliance_status ==
    # COMPLIANT *and* (not requires_full_review or reviewed_at is not
    # None) -- see scripts/approve_ad_copy.py.
    requires_full_review: Mapped[bool] = mapped_column(default=False)
    reviewed_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
