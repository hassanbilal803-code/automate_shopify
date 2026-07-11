"""Module 7 extension (AI conversation responder): answered_by_ai on whatsapp_message_logs

Revision ID: 0015
Revises: 0014
Create Date: 2026-07-12

Module 7 extension: an inbound message that the new AI conversation
responder successfully answers gets `answered_by_ai=True` and
`routed_to_human` flipped back to False (see
whatsapp_repo.mark_ai_answered) -- a human no longer needs to look at
it. `nullable=False` with a `server_default` since every historical row
predates this feature and was, by definition, never AI-answered.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "whatsapp_message_logs",
        sa.Column("answered_by_ai", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("whatsapp_message_logs", "answered_by_ai")
