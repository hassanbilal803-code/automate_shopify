"""
AI-Powered Shopify Category Metafields: the audit log for every product
attribute (Color, Material, Target gender, ...) this app has ever filled
in, from wherever it came from -- user's explicit ask, both for the
audit trail itself (value/source/confidence/timestamp/model) and as the
data the "Metafield Quality" dashboard section aggregates.

One row per (product, attribute_key) -- `save_attribute_value`
(app/repositories/product_attribute_repo.py) upserts on that pair, so
re-running inference for a product updates its own row rather than
accumulating duplicates.
"""
from __future__ import annotations

import enum

from sqlalchemy import Boolean, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values


class AttributeSource(str, enum.Enum):
    """
    Priority 1 (SUPPLIER) always wins over Priority 2 (AI) -- see
    app/tasks/attribute_inference_tasks.py's own docstring for where
    that priority order is actually enforced. No real supplier
    integration populates SUPPLIER yet (every trend/supplier client in
    app/integrations/trend_providers.py is a documented placeholder
    schema pending real accounts) -- this enum value exists so the real
    seam is in place the day one does, not so it's used today.
    """

    SUPPLIER = "supplier"
    AI = "ai"


class AttributeWritePath(str, enum.Enum):
    """
    Real, live-confirmed distinction (see STATUS.md for the full research
    trail): a true Shopify "category metafield" (Color, Pattern, ...) is
    a `list.metaobject_reference` -- a 3-layer reference chain through a
    real Metaobject instance, confirmed for Color/Pattern only so far.
    Any attribute without a confirmed category-metafield mechanism yet
    falls back to a plain `custom.<key>` metafield (the same real
    mechanism `source_url` already uses) rather than being silently
    dropped.
    """

    CATEGORY_METAFIELD = "category_metafield"
    CUSTOM_METAFIELD = "custom_metafield"


class ProductAttributeValue(TimestampMixin, Base):
    __tablename__ = "product_attribute_values"
    __table_args__ = (UniqueConstraint("product_id", "attribute_key", name="uq_product_attribute_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)

    # Our own canonical key (color, pattern, material, target_gender,
    # age_group, safety_certifications, care_instructions, ...) -- not
    # necessarily identical to Shopify's own metafield `key`, since a
    # CUSTOM_METAFIELD write path may use a different key than a real
    # Shopify standard-template key.
    attribute_key: Mapped[str] = mapped_column(String(64))
    value: Mapped[str] = mapped_column(String(500))

    source: Mapped[AttributeSource] = mapped_column(
        SAEnum(AttributeSource, name="attribute_source", values_callable=enum_values)
    )
    # Only ever set for AI-sourced rows -- a real supplier-provided value
    # is by definition Priority 1/highest-trust, no confidence score
    # applies to it. NULL, not 1.0, for SUPPLIER rows -- 1.0 would imply
    # a measured certainty that was never actually computed.
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # e.g. "gemini-3.5-flash" -- NULL for SUPPLIER rows, same reasoning.
    ai_model: Mapped[str | None] = mapped_column(String(64), nullable=True)

    write_path: Mapped[AttributeWritePath] = mapped_column(
        SAEnum(AttributeWritePath, name="attribute_write_path", values_callable=enum_values)
    )
    # False for a row sitting in the human review queue (confidence below
    # Settings.metafield_ai_confidence_threshold, or a regulated-category
    # safety-certification claim -- see attribute_inference_tasks.py) --
    # the row still exists (so the dashboard can count it as
    # "pending_human_review"), it just hasn't reached Shopify yet.
    written_to_shopify: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_human_review: Mapped[bool] = mapped_column(Boolean, default=False)
