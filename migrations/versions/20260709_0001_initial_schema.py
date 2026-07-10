"""initial schema: products, orders, rto_blacklist_entries

Revision ID: 0001
Revises:
Create Date: 2026-07-09

Written by hand rather than via `alembic revision --autogenerate`,
since a from-scratch first migration is just "create everything" and
autogenerate needs a live DB connection to diff against — this doesn't.
Mirrors app/models/{product,order,blacklist}.py exactly; if those
change, this migration does NOT auto-update — write a new revision.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    market_locale = sa.Enum("pakistan_domestic", "international", name="market_locale")
    product_category = sa.Enum(
        "health", "beauty", "electronics", "home", "fashion", "accessories", "toys", "other",
        name="product_category",
    )
    product_status = sa.Enum("draft", "active", "deleted", name="product_status")

    op.create_table(
        "products",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_product_id", sa.String(255), nullable=False),
        sa.Column("shopify_product_id", sa.String(255), nullable=True),
        sa.Column("market", market_locale, nullable=False),
        sa.Column("category", product_category, nullable=False),
        sa.Column("status", product_status, nullable=False, server_default="draft"),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("bullet_points", sa.JSON(), nullable=False),
        sa.Column("seo_search_terms", sa.JSON(), nullable=False),
        sa.Column("raw_cost", sa.Numeric(12, 2), nullable=False),
        sa.Column("listed_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("requires_full_review", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reviewed_at", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_products_source_product_id", "products", ["source_product_id"], unique=True)
    op.create_index("ix_products_shopify_product_id", "products", ["shopify_product_id"], unique=True)

    order_market_locale = sa.Enum("pakistan_domestic", "international", name="order_market_locale")
    order_status = sa.Enum(
        "pending_confirmation", "confirmed", "cancelled", "high_risk_hold", "fulfilled", "rto",
        name="order_status",
    )
    order_risk_tag = sa.Enum("clear", "high_risk_hold", name="order_risk_tag")

    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("shopify_order_id", sa.String(255), nullable=False),
        sa.Column("market", order_market_locale, nullable=False),
        sa.Column("status", order_status, nullable=False, server_default="pending_confirmation"),
        sa.Column("risk_tag", order_risk_tag, nullable=False, server_default="clear"),
        sa.Column("customer_phone", sa.String(32), nullable=False),
        sa.Column("address_line", sa.String(500), nullable=False),
        sa.Column("subtotal", sa.Numeric(12, 2), nullable=False),
        sa.Column("courier_fee", sa.Numeric(12, 2), nullable=True),
        sa.Column("rto_penalty", sa.Numeric(12, 2), nullable=True),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("duplicate_of_order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_orders_shopify_order_id", "orders", ["shopify_order_id"], unique=True)
    op.create_index("ix_orders_customer_phone", "orders", ["customer_phone"])

    op.create_table(
        "rto_blacklist_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("normalized_phone", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(255), nullable=False),
        sa.Column("rto_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(
        "ix_rto_blacklist_entries_normalized_phone", "rto_blacklist_entries", ["normalized_phone"], unique=True
    )


def downgrade() -> None:
    op.drop_table("rto_blacklist_entries")
    op.drop_table("orders")
    op.drop_table("products")

    sa.Enum(name="order_risk_tag").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="order_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="order_market_locale").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="product_status").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="product_category").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="market_locale").drop(op.get_bind(), checkfirst=True)
