"""ad copy: generated headline/body drafts + compliance status

Revision ID: 0005
Revises: 0004
Create Date: 2026-07-10

Day 18: backs the restricted-terms compliance filter and rewrite loop --
see app/services/ad_copy_filter.py and app/ai/ad_copy_client.py.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ad_copy_compliance_status = sa.Enum("compliant", "needs_review", name="ad_copy_compliance_status")

    op.create_table(
        "ad_copy",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("headline", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("compliance_status", ad_copy_compliance_status, nullable=False),
        sa.Column("rewrite_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_ad_copy_product_id", "ad_copy", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_ad_copy_product_id", table_name="ad_copy")
    op.drop_table("ad_copy")
    sa.Enum(name="ad_copy_compliance_status").drop(op.get_bind(), checkfirst=True)
