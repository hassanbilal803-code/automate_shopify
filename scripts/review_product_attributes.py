#!/usr/bin/env python3
"""
AI-Powered Shopify Category Metafields: the human review queue for
attribute values the AI inferred but didn't clear the auto-write bar --
either below `Settings.metafield_ai_confidence_threshold` (default 0.90)
or a regulated-category `safety_certifications` claim, which always
requires a human regardless of confidence (see
app/tasks/attribute_inference_tasks.py's own docstring).

This does NOT gate the product itself going live -- by the user's
explicit instruction, the AI decides publish on its own (the existing
regulated-category / sampled review gate in app/tasks/product_pipeline.py
already covers that). This queue is purely supplementary: a product sits
fully published in the store with or without a pending row here. Approving
or rejecting a row here only adds/skips one extra category metafield on an
already-live product.

Deliberately a standalone CLI script, not an HTTP endpoint -- same
reasoning as scripts/approve_reviewed_product.py (no admin-facing HTTP
surface in this app on purpose, see Day 29's RBAC review in STATUS.md).

Usage:
    python scripts/review_product_attributes.py            # interactive, one row at a time
    python scripts/review_product_attributes.py list        # just list, no prompts
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Running this file directly puts only `scripts/` on sys.path, not the
# project root -- `import app` would fail. See business_dashboard.py's
# identical comment.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.integrations.shopify_admin import ShopifyAdminError, ShopifyPublisher
from app.models.product_attribute import ProductAttributeValue
from app.repositories import product_attribute_repo, product_repo


def _format_confidence(confidence: float | None) -> str:
    if confidence is None:
        return "n/a"
    return f"{confidence * 100:.0f}%"


async def _list_pending() -> list[tuple[ProductAttributeValue, str]]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            rows = await product_attribute_repo.list_pending_human_review(session, limit=500)
            enriched = []
            for row in rows:
                product = await product_repo.get_by_id(session, row.product_id)
                title = product.title or product.raw_title if product else "(product not found)"
                enriched.append((row, title))
            return enriched
    finally:
        await engine.dispose()


async def _print_list() -> None:
    pending = await _list_pending()
    if not pending:
        print("No attribute values currently held for review.")
        return
    print(f"{'id':<8} {'product_id':<12} {'attribute':<22} {'value':<24} {'confidence':<10} title")
    for row, title in pending:
        print(
            f"{row.id:<8} {row.product_id:<12} {row.attribute_key:<22} {row.value[:24]:<24} "
            f"{_format_confidence(row.confidence):<10} {title}"
        )
    print(f"\n{len(pending)} attribute value(s) held for review.")


async def _write_to_shopify(session: AsyncSession, row: ProductAttributeValue, *, value: str) -> None:
    settings = get_settings()
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        product = await product_repo.get_by_id(session, row.product_id)
        if product is None or product.shopify_product_id is None:
            print(f"  -> product_id={row.product_id} has no live Shopify product, cannot write. Skipping.")
            return
        publisher = ShopifyPublisher(settings, redis_client=redis_client)
        try:
            await publisher.attach_category_metafields(
                shopify_product_id=product.shopify_product_id, attributes={row.attribute_key: value}
            )
        except ShopifyAdminError as exc:
            print(f"  -> Shopify write failed: {exc}")
            return
        row.value = value
        await product_attribute_repo.mark_written_to_shopify(session, row)
        print(f"  -> wrote {row.attribute_key}={value!r} to Shopify and marked reviewed.")
    finally:
        await redis_client.aclose()


async def _interactive_review() -> None:
    pending = await _list_pending()
    if not pending:
        print("No attribute values currently held for review.")
        return

    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            for row, title in pending:
                # Re-fetch inside this session -- `row` above came from a
                # short-lived session in _list_pending().
                fresh = await product_attribute_repo.get_by_id(session, row.id)
                if fresh is None or fresh.written_to_shopify:
                    continue  # resolved by an earlier iteration of this same loop, or elsewhere, since this started

                print(f"\nProduct #{fresh.product_id} -- {title}")
                print(f"\nSupplier:\n  {fresh.attribute_key} = NULL")
                print(f"\nAI:\n  {fresh.attribute_key} = {fresh.value}\n  Confidence = {_format_confidence(fresh.confidence)}")

                while True:
                    choice = input("\nApprove / Reject / Edit / Skip? [a/r/e/s]: ").strip().lower()
                    if choice in ("a", "approve"):
                        await _write_to_shopify(session, fresh, value=fresh.value)
                        break
                    if choice in ("r", "reject"):
                        await product_attribute_repo.delete_attribute_value(session, fresh)
                        print("  -> rejected, row deleted.")
                        break
                    if choice in ("e", "edit"):
                        new_value = input(f"  New value for {fresh.attribute_key}: ").strip()
                        if not new_value:
                            print("  Empty value, try again.")
                            continue
                        await _write_to_shopify(session, fresh, value=new_value)
                        break
                    if choice in ("s", "skip"):
                        print("  -> skipped, left pending.")
                        break
                    print("  Please enter a, r, e, or s.")
                await session.commit()
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("list", help="list every attribute value currently held for review, no prompts")
    args = parser.parse_args()

    if args.command == "list":
        asyncio.run(_print_list())
    else:
        asyncio.run(_interactive_review())


if __name__ == "__main__":
    main()
