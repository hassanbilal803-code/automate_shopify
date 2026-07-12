"""
AI-Powered Shopify Category Metafields: repository helpers for the
`product_attribute_values` audit table -- see app/models/product_attribute.py.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product_attribute import AttributeSource, AttributeWritePath, ProductAttributeValue


async def get_by_product_and_key(
    session: AsyncSession, *, product_id: int, attribute_key: str
) -> ProductAttributeValue | None:
    result = await session.execute(
        select(ProductAttributeValue).where(
            ProductAttributeValue.product_id == product_id,
            ProductAttributeValue.attribute_key == attribute_key,
        )
    )
    return result.scalars().first()


async def list_by_product(session: AsyncSession, product_id: int) -> list[ProductAttributeValue]:
    result = await session.execute(
        select(ProductAttributeValue)
        .where(ProductAttributeValue.product_id == product_id)
        .order_by(ProductAttributeValue.attribute_key)
    )
    return list(result.scalars().all())


async def save_attribute_value(
    session: AsyncSession,
    *,
    product_id: int,
    attribute_key: str,
    value: str,
    source: AttributeSource,
    write_path: AttributeWritePath,
    confidence: float | None = None,
    ai_model: str | None = None,
    written_to_shopify: bool = False,
    requires_human_review: bool = False,
) -> ProductAttributeValue:
    """
    Upsert on (product_id, attribute_key) -- re-running inference for a
    product (e.g. after a human-review reject-and-retry) updates its own
    row rather than accumulating duplicates, matching the table's own
    UniqueConstraint.
    """
    existing = await get_by_product_and_key(session, product_id=product_id, attribute_key=attribute_key)
    if existing is not None:
        existing.value = value
        existing.source = source
        existing.write_path = write_path
        existing.confidence = confidence
        existing.ai_model = ai_model
        existing.written_to_shopify = written_to_shopify
        existing.requires_human_review = requires_human_review
        await session.flush()
        return existing

    entry = ProductAttributeValue(
        product_id=product_id,
        attribute_key=attribute_key,
        value=value,
        source=source,
        write_path=write_path,
        confidence=confidence,
        ai_model=ai_model,
        written_to_shopify=written_to_shopify,
        requires_human_review=requires_human_review,
    )
    session.add(entry)
    await session.flush()
    return entry


async def list_pending_human_review(session: AsyncSession, *, limit: int = 200) -> list[ProductAttributeValue]:
    result = await session.execute(
        select(ProductAttributeValue)
        .where(
            ProductAttributeValue.requires_human_review.is_(True),
            ProductAttributeValue.written_to_shopify.is_(False),
        )
        .order_by(ProductAttributeValue.id)
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_by_id(session: AsyncSession, attribute_value_id: int) -> ProductAttributeValue | None:
    result = await session.execute(
        select(ProductAttributeValue).where(ProductAttributeValue.id == attribute_value_id)
    )
    return result.scalars().first()


async def mark_written_to_shopify(session: AsyncSession, entry: ProductAttributeValue) -> None:
    entry.written_to_shopify = True
    entry.requires_human_review = False
    await session.flush()


async def delete_attribute_value(session: AsyncSession, entry: ProductAttributeValue) -> None:
    await session.delete(entry)
    await session.flush()


async def get_quality_stats(session: AsyncSession) -> dict:
    """
    Backs the dashboard's "Metafield Quality" section: total rows, split
    by source, missing/pending-review count, average AI confidence.
    """
    from sqlalchemy import func

    total_result = await session.execute(select(func.count(ProductAttributeValue.id)))
    total = total_result.scalar_one()

    supplier_result = await session.execute(
        select(func.count(ProductAttributeValue.id)).where(ProductAttributeValue.source == AttributeSource.SUPPLIER)
    )
    filled_from_supplier = supplier_result.scalar_one()

    ai_result = await session.execute(
        select(func.count(ProductAttributeValue.id)).where(ProductAttributeValue.source == AttributeSource.AI)
    )
    filled_by_ai = ai_result.scalar_one()

    pending_result = await session.execute(
        select(func.count(ProductAttributeValue.id)).where(ProductAttributeValue.requires_human_review.is_(True))
    )
    pending_human_review = pending_result.scalar_one()

    avg_confidence_result = await session.execute(
        select(func.avg(ProductAttributeValue.confidence)).where(ProductAttributeValue.confidence.is_not(None))
    )
    avg_confidence = avg_confidence_result.scalar_one()

    written_result = await session.execute(
        select(func.count(ProductAttributeValue.id)).where(ProductAttributeValue.written_to_shopify.is_(True))
    )
    written_to_shopify = written_result.scalar_one()

    return {
        "total_attributes": total,
        "filled_from_supplier": filled_from_supplier,
        "filled_by_ai": filled_by_ai,
        "written_to_shopify": written_to_shopify,
        "pending_human_review": pending_human_review,
        "avg_ai_confidence": round(avg_confidence, 4) if avg_confidence is not None else None,
    }
