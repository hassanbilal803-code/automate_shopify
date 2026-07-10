"""fix created_at/updated_at NOT NULL drift between models and migrations

Revision ID: 0009
Revises: 0008
Create Date: 2026-07-10

`alembic check` (run as part of this session's "keep auditing" pass)
found that every table's created_at/updated_at columns were created
nullable=True (the default for a bare sa.Column(...) in every migration
since 0001), while app.models.base.TimestampMixin's `Mapped[datetime]`
declaration has always meant NOT NULL on the ORM side. Every row ever
written through the repository layer already has both columns populated
(server_default=func.now(), and nothing sets them to None), so this is a
schema-integrity gap, not a behavior change -- confirmed zero existing
NULL rows across all seven tables before writing this migration.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_TABLES = [
    "products",
    "orders",
    "order_line_items",
    "whatsapp_message_logs",
    "rto_blacklist_entries",
    "ad_copy",
    "guardrail_alerts",
]


def upgrade() -> None:
    for table in _TABLES:
        op.alter_column(table, "created_at", existing_type=sa.DateTime(timezone=True), nullable=False)
        op.alter_column(table, "updated_at", existing_type=sa.DateTime(timezone=True), nullable=False)


def downgrade() -> None:
    for table in _TABLES:
        op.alter_column(table, "updated_at", existing_type=sa.DateTime(timezone=True), nullable=True)
        op.alter_column(table, "created_at", existing_type=sa.DateTime(timezone=True), nullable=True)
