"""supplier order automation: structured shipping fields on orders

Revision ID: 0013
Revises: 0012
Create Date: 2026-07-11

Module 6 extension (supplier order automation): placing a real supplier
order needs a structured shipping address (recipient name, city, ISO
country code, postal code) -- until now `Order` only stored a single
combined `address_line` string (fine for a courier waybill/WhatsApp
display, not enough for a supplier order-placement API). All four new
columns are nullable: every historical order predates this and genuinely
lacks the data, and even a future order can lack e.g. a postal code if
Shopify's own payload omits it -- app.tasks.supplier_order_tasks treats
missing required fields as a placement failure (recorded on the line
item's supplier_order_error), never a fabricated value.

These are PII, same as the existing address_line/customer_phone columns
-- app.repositories.order_repo.scrub_expired_order_pii and
erase_order_pii_now are updated in the same change to redact them too.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("customer_name", sa.String(255), nullable=True))
    op.add_column("orders", sa.Column("shipping_city", sa.String(255), nullable=True))
    op.add_column("orders", sa.Column("shipping_country_code", sa.String(2), nullable=True))
    op.add_column("orders", sa.Column("shipping_postal_code", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "shipping_postal_code")
    op.drop_column("orders", "shipping_country_code")
    op.drop_column("orders", "shipping_city")
    op.drop_column("orders", "customer_name")
