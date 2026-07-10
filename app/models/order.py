"""Day 12/13/15: the order record fraud, WhatsApp confirmation, and the
split-shipment router all read/write."""
from __future__ import annotations

import enum
from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Enum as SAEnum, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values
from app.schemas.enrichment import MarketLocale
from app.services.fraud import RiskTag


class OrderStatus(str, enum.Enum):
    PENDING_CONFIRMATION = "pending_confirmation"  # Day 13: awaiting WhatsApp confirm
    CONFIRMED = "confirmed"  # Day 22: triggers courier waybill generation
    CANCELLED = "cancelled"
    HIGH_RISK_HOLD = "high_risk_hold"  # Day 12: blacklist/dedup hit
    FULFILLED = "fulfilled"
    RTO = "rto"  # Day 24: returned to origin


class Order(TimestampMixin, Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    shopify_order_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)

    market: Mapped[MarketLocale] = mapped_column(
        SAEnum(MarketLocale, name="order_market_locale", values_callable=enum_values)
    )
    status: Mapped[OrderStatus] = mapped_column(
        SAEnum(OrderStatus, name="order_status", values_callable=enum_values),
        default=OrderStatus.PENDING_CONFIRMATION,
    )
    risk_tag: Mapped[RiskTag] = mapped_column(
        SAEnum(RiskTag, name="order_risk_tag", values_callable=enum_values), default=RiskTag.CLEAR
    )

    customer_phone: Mapped[str] = mapped_column(String(32), index=True)
    address_line: Mapped[str] = mapped_column(String(500))

    # Module 6 extension (supplier order automation): structured shipping
    # detail a supplier order-placement API needs beyond the combined
    # `address_line` string above -- nullable because every order that
    # predates this column genuinely lacks it, and even a new one can lack
    # e.g. a postal code if Shopify's payload omits it (see
    # app.webhooks.shopify_mapping.parse_order_created_payload). Same PII
    # classification as address_line/customer_phone -- scrubbed by
    # order_repo.scrub_expired_order_pii/erase_order_pii_now.
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_city: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)
    shipping_postal_code: Mapped[str | None] = mapped_column(String(32), nullable=True)

    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    courier_fee: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    rto_penalty: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)  # Day 24
    currency: Mapped[str] = mapped_column(String(3))

    duplicate_of_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id"), nullable=True
    )  # Day 12: set when find_duplicate_order() matches a prior order

    # Day 13 [CRITICAL]: captured at Shopify checkout (a note_attributes
    # entry), never inferred -- no template send happens for an order
    # without explicit opt-in, regardless of market or risk tag.
    whatsapp_opt_in: Mapped[bool] = mapped_column(default=False)
    # Day 13: Meta only allows free-form (non-template) replies within 24h
    # of the customer's *last inbound message* -- this is that timestamp,
    # updated every time we log an inbound WhatsApp message for this order.
    last_customer_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Day 15: derived from grouping this order's line items by vendor
    # (see app/services/split_shipment.py) -- 1 means every item ships
    # from the same vendor as a single parcel; >1 means the courier fee
    # gets charged once per group, not once per order.
    fulfillment_group_count: Mapped[int] = mapped_column(default=1)
    # Null whenever any line item's cost is unknown (product not yet
    # ingested) -- never silently reported as zero or as a guess.
    estimated_net_profit: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)

    # Day 22: populated once a courier waybill is actually booked for a
    # WhatsApp-confirmed order -- distinct from `courier_fee` above,
    # which stays null until this happens (the Day 9 pricing formula
    # uses a separate settings-level *estimate*, not this real quoted
    # fee, so an order that never reaches CONFIRMED correctly shows no
    # real courier_fee at all rather than a guess).
    waybill_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    courier_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    courier_waybill_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
