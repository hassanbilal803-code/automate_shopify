"""Video Generation Engine: product_video_* columns on products

Revision ID: 0018
Revises: 0017
Create Date: 2026-07-13

Same shape as migration 0017's three_d_model_* columns, applied to the
Video Generation Engine (LTX-Video): persists the attached clip's URL
and which source image it was generated from, so
app.tasks.video_generation_tasks can reuse an existing video instead of
regenerating one for the same image on every publish/resume. All
nullable -- every historical row correctly has no video yet.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("product_video_url", sa.String(length=1000), nullable=True))
    op.add_column("products", sa.Column("product_video_source_image_url", sa.String(length=1000), nullable=True))
    op.add_column(
        "products", sa.Column("product_video_generated_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("products", "product_video_generated_at")
    op.drop_column("products", "product_video_source_image_url")
    op.drop_column("products", "product_video_url")
