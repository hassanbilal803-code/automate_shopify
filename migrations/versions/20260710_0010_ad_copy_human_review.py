"""ad copy human review gate: requires_full_review/reviewed_at on ad_copy

Revision ID: 0010
Revises: 0009
Create Date: 2026-07-10

Found this session ("keep auditing"): CLAUDE.md's production bar
requires "no direct LLM-to-storefront path in regulated categories" for
every AI-generated customer-facing text, but Day 18's ad_copy pipeline
only ever gated on the automated keyword filter (compliance_status) --
a regulated-category product's ad copy could reach COMPLIANT ("ready
for Day 19 to use") without a human ever reviewing it. Mirrors
Product.requires_full_review/reviewed_at exactly.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ad_copy", sa.Column("requires_full_review", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("ad_copy", sa.Column("reviewed_at", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("ad_copy", "reviewed_at")
    op.drop_column("ad_copy", "requires_full_review")
