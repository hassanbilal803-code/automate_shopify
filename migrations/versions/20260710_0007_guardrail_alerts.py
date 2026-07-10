"""guardrail alerts: durable record of guardrail breaches

Revision ID: 0007
Revises: 0006
Create Date: 2026-07-10

Day 26 [HARDENING]: backs the credential-free half of "alerting/paging
wired to error tracker and circuit breakers" -- see
app/services/alerting.py.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    alert_severity = sa.Enum("warning", "critical", name="alert_severity")

    op.create_table(
        "guardrail_alerts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("severity", alert_severity, nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("context", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_guardrail_alerts_name", "guardrail_alerts", ["name"])


def downgrade() -> None:
    op.drop_index("ix_guardrail_alerts_name", table_name="guardrail_alerts")
    op.drop_table("guardrail_alerts")
    sa.Enum(name="alert_severity").drop(op.get_bind(), checkfirst=True)
