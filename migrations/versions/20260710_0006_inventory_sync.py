"""inventory sync: supplier stock/price polling state on products

Revision ID: 0006
Revises: 0005
Create Date: 2026-07-10

Day 11: backs the real-time inventory & price sync daemon -- see
app/services/inventory_sync.py and app/tasks/inventory_sync_tasks.py.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    supplier_source = sa.Enum("primary", "backup", name="supplier_source")
    supplier_source.create(op.get_bind(), checkfirst=True)

    op.add_column("products", sa.Column("is_in_stock", sa.Boolean(), nullable=False, server_default="true"))
    op.add_column("products", sa.Column("supplier_stock_quantity", sa.Integer(), nullable=True))
    op.add_column(
        "products", sa.Column("last_inventory_synced_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "products",
        sa.Column("inventory_sync_consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "products",
        sa.Column("supplier_source", supplier_source, nullable=False, server_default="primary"),
    )


def downgrade() -> None:
    op.drop_column("products", "supplier_source")
    op.drop_column("products", "inventory_sync_consecutive_failures")
    op.drop_column("products", "last_inventory_synced_at")
    op.drop_column("products", "supplier_stock_quantity")
    op.drop_column("products", "is_in_stock")
    sa.Enum(name="supplier_source").drop(op.get_bind(), checkfirst=True)
