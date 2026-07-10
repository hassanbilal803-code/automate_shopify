"""courier waybill: fields populated once Day 22's courier integration books a waybill

Revision ID: 0008
Revises: 0007
Create Date: 2026-07-10

Day 22: backs the courier waybill generation flow -- see
app/tasks/courier_tasks.py and app/integrations/courier_client.py.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("waybill_number", sa.String(64), nullable=True))
    op.add_column("orders", sa.Column("courier_name", sa.String(32), nullable=True))
    op.add_column("orders", sa.Column("courier_waybill_generated_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "courier_waybill_generated_at")
    op.drop_column("orders", "courier_name")
    op.drop_column("orders", "waybill_number")
