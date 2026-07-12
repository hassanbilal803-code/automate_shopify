"""3D Model Generation Engine: three_d_model_* columns on products

Revision ID: 0017
Revises: 0016
Create Date: 2026-07-13

Persists the attached GLB's URL and which source image it was generated
from, so app.tasks.three_d_generation_tasks can reuse an existing model
instead of regenerating one for the same image on every publish/resume.
All nullable -- every historical row correctly has no 3D model yet, and
a product with 3D generation disabled/not configured never populates
these.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("three_d_model_url", sa.String(length=1000), nullable=True))
    op.add_column("products", sa.Column("three_d_model_source_image_url", sa.String(length=1000), nullable=True))
    op.add_column(
        "products", sa.Column("three_d_model_generated_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("products", "three_d_model_generated_at")
    op.drop_column("products", "three_d_model_source_image_url")
    op.drop_column("products", "three_d_model_url")
