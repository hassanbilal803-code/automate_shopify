"""supplier order automation: placement/tracking fields on order_line_items

Revision ID: 0012
Revises: 0011
Create Date: 2026-07-11

Module 6 extension (supplier order automation): once a customer confirms
a COD order over WhatsApp (or, once Day 5's real card capture exists,
whenever a paid order is ready), a real supplier order should be placed
automatically for any line item sourced from a supplier this app can
place orders with (CJdropshipping today -- see
app.tasks.supplier_order_tasks). These four columns are inherently
sparse/optional (absent until an order is actually placed, absent again
until it actually ships), so nullable=True with no server_default is
correct here -- unlike migration 0011's origin/needs_shopify_product_creation,
which needed a NOT NULL default because every existing row already has a
definite origin.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_line_items", sa.Column("supplier_order_id", sa.String(255), nullable=True))
    op.add_column(
        "order_line_items",
        sa.Column("supplier_order_placed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("order_line_items", sa.Column("supplier_order_error", sa.String(2000), nullable=True))
    op.add_column("order_line_items", sa.Column("tracking_number", sa.String(255), nullable=True))
    op.add_column("order_line_items", sa.Column("tracking_carrier", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("order_line_items", "tracking_carrier")
    op.drop_column("order_line_items", "tracking_number")
    op.drop_column("order_line_items", "supplier_order_error")
    op.drop_column("order_line_items", "supplier_order_placed_at")
    op.drop_column("order_line_items", "supplier_order_id")
