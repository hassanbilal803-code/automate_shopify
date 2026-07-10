"""product pipeline state: pending_enrichment status + nullable enrichment fields

Revision ID: 0002
Revises: 0001
Create Date: 2026-07-09

Day 7-10 wiring needs a product row to exist from the moment the webhook
lands, before AI enrichment (Day 8) has produced a title/bullets/SEO terms/
price. Those columns become nullable; a new `pending_enrichment` status
value marks that in-between state; `enrichment_failed` marks a row that
exhausted retries or hit the Day 8 spend cap. `raw_image_urls` backs the
Day 9 quality filter (auto-delete listings missing images).

The new enum values are added in their own autocommit block, outside this
migration's transaction -- Postgres forbids using a value added by
ALTER TYPE ... ADD VALUE in the *same* transaction that added it (raises
`UnsafeNewEnumValueUsageError`), and this migration's own `ALTER COLUMN
... SET DEFAULT 'pending_enrichment'` a few lines down does exactly that
if the ADD VALUE runs in the same transaction. `autocommit_block()` commits
the ADD VALUE statements immediately, so by the time the rest of this
migration runs (in its own transaction), the new values are already visible.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE product_status ADD VALUE IF NOT EXISTS 'pending_enrichment'")
        op.execute("ALTER TYPE product_status ADD VALUE IF NOT EXISTS 'enrichment_failed'")

    op.alter_column("products", "title", existing_type=sa.String(255), nullable=True)
    op.alter_column("products", "bullet_points", existing_type=sa.JSON(), nullable=True)
    op.alter_column("products", "seo_search_terms", existing_type=sa.JSON(), nullable=True)
    op.alter_column("products", "listed_price", existing_type=sa.Numeric(12, 2), nullable=True)
    op.alter_column(
        "products", "status", existing_type=sa.Enum(name="product_status"), server_default="pending_enrichment"
    )

    op.add_column(
        "products",
        sa.Column("raw_image_urls", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
    )
    op.add_column("products", sa.Column("enrichment_error", sa.String(2000), nullable=True))
    op.add_column(
        "products",
        sa.Column("enrichment_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    # Raw supplier/Shopify title + description are the actual input to Day 8
    # AI enrichment -- captured verbatim from the product-created webhook
    # payload so the Celery task has something to enrich *from*.
    op.add_column(
        "products",
        sa.Column("raw_title", sa.String(500), nullable=False, server_default=""),
    )
    op.add_column("products", sa.Column("raw_description", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "raw_description")
    op.drop_column("products", "raw_title")
    op.drop_column("products", "enrichment_attempts")
    op.drop_column("products", "enrichment_error")
    op.drop_column("products", "raw_image_urls")

    op.alter_column("products", "status", existing_type=sa.Enum(name="product_status"), server_default="draft")
    op.alter_column("products", "listed_price", existing_type=sa.Numeric(12, 2), nullable=False)
    op.alter_column("products", "seo_search_terms", existing_type=sa.JSON(), nullable=False)
    op.alter_column("products", "bullet_points", existing_type=sa.JSON(), nullable=False)
    op.alter_column("products", "title", existing_type=sa.String(255), nullable=False)

    # Postgres cannot drop a single enum value -- downgrading past this
    # migration requires recreating the enum type without it. Left as a
    # manual step since no data should exist in 'pending_enrichment' or
    # 'enrichment_failed' by the time anyone downgrades past this revision.
