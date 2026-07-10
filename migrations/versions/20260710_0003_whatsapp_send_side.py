"""whatsapp send-side: opt-in, session window, message log

Revision ID: 0003
Revises: 0002
Create Date: 2026-07-10

Day 13/14: backs the WhatsApp Confirm/Cancel state machine.
`orders.whatsapp_opt_in` and `orders.last_customer_message_at` drive the
send-side gate and the 24-hour session-window check; `whatsapp_message_logs`
is the transcript table backing HITL routing and the retention/deletion
timer required by the Day 14 [HIGH] / P0.4 data-protection requirement.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("whatsapp_opt_in", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "orders",
        sa.Column("last_customer_message_at", sa.DateTime(timezone=True), nullable=True),
    )

    whatsapp_message_direction = sa.Enum("inbound", "outbound", name="whatsapp_message_direction")

    op.create_table(
        "whatsapp_message_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=True),
        sa.Column("phone", sa.String(32), nullable=False),
        sa.Column("direction", whatsapp_message_direction, nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("template_name", sa.String(255), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("routed_to_human", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_whatsapp_message_logs_order_id", "whatsapp_message_logs", ["order_id"])
    op.create_index("ix_whatsapp_message_logs_phone", "whatsapp_message_logs", ["phone"])
    # Retention purge (Day 14 [HIGH]) queries "everything older than N
    # days" -- an index on created_at keeps that a range scan instead of
    # a full table scan as the transcript table grows.
    op.create_index("ix_whatsapp_message_logs_created_at", "whatsapp_message_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_whatsapp_message_logs_created_at", table_name="whatsapp_message_logs")
    op.drop_index("ix_whatsapp_message_logs_phone", table_name="whatsapp_message_logs")
    op.drop_index("ix_whatsapp_message_logs_order_id", table_name="whatsapp_message_logs")
    op.drop_table("whatsapp_message_logs")
    sa.Enum(name="whatsapp_message_direction").drop(op.get_bind(), checkfirst=True)

    op.drop_column("orders", "last_customer_message_at")
    op.drop_column("orders", "whatsapp_opt_in")
