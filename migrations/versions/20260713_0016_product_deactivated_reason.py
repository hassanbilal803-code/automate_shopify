"""Module 1 extension (post-publish lifecycle review): deactivated_reason on products

Revision ID: 0016
Revises: 0015
Create Date: 2026-07-13

Distinguishes a product set back to DRAFT for proven underperformance
(app.tasks.product_lifecycle_tasks) from Day 11's transient
out-of-stock DRAFT toggle, which never touches this column. Nullable,
no server_default needed for a real value (every historical row is
correctly NULL -- nothing before this feature was ever deactivated for
this reason).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("deactivated_reason", sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "deactivated_reason")
