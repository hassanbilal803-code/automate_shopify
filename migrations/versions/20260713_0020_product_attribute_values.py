"""AI-Powered Shopify Category Metafields: product_attribute_values

Revision ID: 0020
Revises: 0019
Create Date: 2026-07-13

User's explicit ask: a full audit log (value/source/confidence/
timestamp/model) for every category metafield this app fills in,
whether from real supplier data (Priority 1, not populated by any real
supplier integration yet) or AI inference (Priority 2, confidence-gated
at Settings.metafield_ai_confidence_threshold). One row per
(product, attribute_key) -- see app/models/product_attribute.py.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_attribute_values",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("attribute_key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.String(length=500), nullable=False),
        sa.Column(
            "source",
            sa.Enum("supplier", "ai", name="attribute_source"),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("ai_model", sa.String(length=64), nullable=True),
        sa.Column(
            "write_path",
            sa.Enum("category_metafield", "custom_metafield", name="attribute_write_path"),
            nullable=False,
        ),
        sa.Column("written_to_shopify", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("requires_human_review", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("product_id", "attribute_key", name="uq_product_attribute_key"),
    )
    op.create_index("ix_product_attribute_values_product_id", "product_attribute_values", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_product_attribute_values_product_id", table_name="product_attribute_values")
    op.drop_table("product_attribute_values")
    sa.Enum(name="attribute_source").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="attribute_write_path").drop(op.get_bind(), checkfirst=True)
