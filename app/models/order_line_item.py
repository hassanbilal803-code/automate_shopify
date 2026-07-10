"""Day 15: line items on an order -- backs the split-shipment router's vendor grouping."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Numeric, String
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

    # Module 6 (supplier order automation): populated once a real
    # supplier order is placed for this line item (see
    # app/tasks/supplier_order_tasks.py) -- only for line items whose
    # Product.origin indicates a supplier this app can place orders
    # with (CJdropshipping today). `supplier_order_error` mirrors
    # Product.enrichment_error's convention: why a placement attempt
    # failed, so a human can investigate without digging through logs.
    supplier_order_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    supplier_order_placed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    supplier_order_error: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # Populated later, once app.tasks.supplier_order_tasks.sync_supplier_tracking_numbers
    # polls the supplier and finds the order has actually shipped.
    tracking_number: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tracking_carrier: Mapped[str | None] = mapped_column(String(64), nullable=True)
