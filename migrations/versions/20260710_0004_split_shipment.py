"""split-shipment router: order line items + profitability fields

Revision ID: 0004
Revises: 0003
Create Date: 2026-07-10

Day 15: `order_line_items` backs the vendor-grouping the split-shipment
router reads; `fulfillment_group_count` / `estimated_net_profit` on
`orders` are the derived results, recomputed at order-processing time
(see app/services/split_shipment.py and app/webhooks/shopify.py).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("fulfillment_group_count", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("orders", sa.Column("estimated_net_profit", sa.Numeric(12, 2), nullable=True))

    op.create_table(
        "order_line_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("source_product_id", sa.String(255), nullable=False),
        sa.Column("vendor", sa.String(255), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("unit_cost", sa.Numeric(12, 2), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_order_line_items_order_id", "order_line_items", ["order_id"])
    op.create_index("ix_order_line_items_source_product_id", "order_line_items", ["source_product_id"])


def downgrade() -> None:
    op.drop_index("ix_order_line_items_source_product_id", table_name="order_line_items")
    op.drop_index("ix_order_line_items_order_id", table_name="order_line_items")
    op.drop_table("order_line_items")

    op.drop_column("orders", "estimated_net_profit")
    op.drop_column("orders", "fulfillment_group_count")
