"""Real source-listing traceability: source_url on products

Revision ID: 0019
Revises: 0018
Create Date: 2026-07-13

User's explicit ask ("where is the link of original thing how can i
check the original item"), found genuinely missing live this session:
WebTrendSearchProvider already captures a real source_url per candidate
but was discarding it after hashing it into source_product_id, never
persisting the URL itself. Nullable -- webhook-sourced (AutoDS) products
never had a discovery source URL, and older discovery-sourced rows
predate this column.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("source_url", sa.String(length=2000), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "source_url")
