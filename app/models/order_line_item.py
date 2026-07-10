"""Day 15: line items on an order -- backs the split-shipment router's vendor grouping."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class OrderLineItem(TimestampMixin, Base):
    __tablename__ = "order_line_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)

    source_product_id: Mapped[str] = mapped_column(String(255), index=True)
    # Shopify supplies vendor directly on each order line item -- no
    # lookup against our own Product table needed for this field.
    vendor: Mapped[str] = mapped_column(String(255))
    quantity: Mapped[int] = mapped_column()
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    # Populated by looking up our own Product.raw_cost by source_product_id
    # at order-processing time -- null when we haven't ingested that
    # product yet, in which case this order's profitability is reported
    # as indeterminate rather than silently wrong (see services/split_shipment.py).
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
