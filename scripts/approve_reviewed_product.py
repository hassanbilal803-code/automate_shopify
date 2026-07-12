#!/usr/bin/env python3
"""
Day 8 [HIGH]: the human review queue tool -- list what's currently held
for review (either the regulated-category gate or the sampling gate,
both of which use the same Draft hold), approve one by id to resume the
pipeline from after enrichment straight through to publish, or reject
one with a reason if the reviewer decides it should never go live.

Deliberately a CLI script, not an HTTP endpoint -- same reasoning as
scripts/business_dashboard.py and scripts/process_data_subject_request.py:
Day 29's RBAC review found zero admin-facing HTTP surfaces in this app
on purpose, and an unauthenticated "list/publish anything" HTTP route
would be a far worse mistake than either of those two read/data-rights
tools.

Usage:
    python scripts/approve_reviewed_product.py list
    python scripts/approve_reviewed_product.py show <product_id>
    python scripts/approve_reviewed_product.py approve <product_id>
    python scripts/approve_reviewed_product.py reject <product_id> "<reason>"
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

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.repositories import product_repo
from app.tasks.product_pipeline import reject_reviewed_product_async, resume_reviewed_product_async


async def _list_pending() -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            pending = await product_repo.list_pending_review(session, limit=500)
    finally:
        await engine.dispose()

    if not pending:
        print("No products currently held for review.")
        return

    print(f"{'id':<8} {'category':<14} {'regulated':<10} {'title'}")
    for product in pending:
        print(
            f"{product.id:<8} {product.category.value:<14} "
            f"{'yes' if product.requires_full_review else 'no':<10} {product.title or '(no title)'}"
        )
    print(f"\n{len(pending)} product(s) held. Inspect one before deciding:")
    print(f"    python {sys.argv[0]} show <product_id>")


async def _show_product(product_id: int) -> None:
    """
    A reviewer can't meaningfully approve or reject a listing from the
    one-line `list` summary alone -- this prints everything the AI provider
    actually generated (title, bullet points, SEO terms) plus the raw
    source data it was generated from, so a decision is based on the
    real content, not just a title and a category flag.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            product = await product_repo.get_by_id(session, product_id)
    finally:
        await engine.dispose()

    if product is None:
        print(f"product_id={product_id} not found")
        return

    print(f"product_id:        {product.id}")
    print(f"status:             {product.status.value}")
    print(f"category:           {product.category.value}")
    print(f"regulated (100% review): {'yes' if product.requires_full_review else 'no'}")
    print(f"market:             {product.market.value}")
    print(f"raw_title (source): {product.raw_title}")
    print(f"raw_cost:           {product.raw_cost} {product.currency}")
    print(f"raw_image_urls:")
    for url in product.raw_image_urls or []:
        print(f"  - {url}")
    print(f"\n--- AI-generated content ---")
    print(f"title:              {product.title}")
    print(f"bullet_points:")
    for point in product.bullet_points or []:
        print(f"  - {point}")
    print(f"seo_search_terms:   {', '.join(product.seo_search_terms or [])}")
    print(f"listed_price:       {product.listed_price}")
    print(f"\nDecide with:")
    print(f"    python {sys.argv[0]} approve {product.id}")
    print(f'    python {sys.argv[0]} reject {product.id} "<reason>"')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="list every product currently held for review")

    show_parser = subparsers.add_parser("show", help="show a held product's full generated content before deciding")
    show_parser.add_argument("product_id", type=int)

    approve_parser = subparsers.add_parser("approve", help="approve a held product and resume its pipeline")
    approve_parser.add_argument("product_id", type=int)

    reject_parser = subparsers.add_parser("reject", help="reject a held product -- it never goes live")
    reject_parser.add_argument("product_id", type=int)
    reject_parser.add_argument("reason", help="why this listing was rejected")

    args = parser.parse_args()

    if args.command == "list":
        asyncio.run(_list_pending())
    elif args.command == "show":
        asyncio.run(_show_product(args.product_id))
    elif args.command == "approve":
        result = asyncio.run(resume_reviewed_product_async(args.product_id))
        print(result)
    else:
        result = asyncio.run(reject_reviewed_product_async(args.product_id, reason=args.reason))
        print(result)


if __name__ == "__main__":
    main()
