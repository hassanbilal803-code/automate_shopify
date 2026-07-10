"""product discovery: origin/needs_shopify_product_creation on products

Revision ID: 0011
Revises: 0010
Create Date: 2026-07-10

Module 1 (autonomous product discovery): a discovered product doesn't
exist on Shopify yet, unlike every existing/webhook-sourced product
(where AutoDS already created the Shopify Draft before our webhook
fires). `origin` records where a row came from; `needs_shopify_product_creation`
tells product_pipeline._quality_price_review_and_publish to call the new
ShopifyPublisher.create_product instead of the existing publish_product
(productUpdate-only). Both NOT NULL from creation with a server_default
matching every existing row exactly -- no repeat of the migration 0009
NOT NULL drift lesson.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("origin", sa.String(64), nullable=False, server_default="shopify_webhook"),
    )
    op.add_column(
        "products",
        sa.Column("needs_shopify_product_creation", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("products", "needs_shopify_product_creation")
    op.drop_column("products", "origin")
