"""AI creative (Module 4, content extension): meta fields/alt text/FAQs on products

Revision ID: 0014
Revises: 0013
Create Date: 2026-07-11

Module 4 (AI creative): extends Day 8 enrichment output with SEO
meta_title/meta_description, per-image alt text, and a short FAQ
section -- all Claude-generated, pushed straight to Shopify's own SEO/
image/body fields (no image processing or new storage backend needed).
All four nullable, same "only populated once Day 8 enrichment actually
runs" reasoning as the pre-existing title/bullet_points/seo_search_terms
columns they sit alongside.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("meta_title", sa.String(70), nullable=True))
    op.add_column("products", sa.Column("meta_description", sa.String(160), nullable=True))
    op.add_column("products", sa.Column("image_alt_texts", sa.JSON(), nullable=True))
    op.add_column("products", sa.Column("faqs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "faqs")
    op.drop_column("products", "image_alt_texts")
    op.drop_column("products", "meta_description")
    op.drop_column("products", "meta_title")
