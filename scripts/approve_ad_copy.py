#!/usr/bin/env python3
"""
Day 18 / production-bar: the human review queue tool for ad copy that
needs a human before it's usable, for either of two reasons: (1)
CLAUDE.md requires "every AI-generated customer-facing text passes a
moderation/review step before going live -- no direct LLM-to-storefront
path in regulated categories" -- Day 18's ad copy pipeline only ever
gated on the automated keyword filter (compliance_status), so a
regulated-category product's ad copy could reach COMPLIANT without a
human ever reviewing it; (2) `NEEDS_REVIEW` -- the keyword filter itself
rejected the draft after exhausting rewrite attempts, per
AdCopyComplianceStatus's own docstring ("a human must write this one"),
which had zero visibility anywhere even after (1) was fixed. `approve`
resolves (1); `rewrite` resolves (2), submitting replacement text that's
re-checked against the same filter before being saved. Mirrors
scripts/approve_reviewed_product.py's shape.

Deliberately a CLI script, not an HTTP endpoint -- same reasoning as
scripts/approve_reviewed_product.py: Day 29's RBAC review found zero
admin-facing HTTP surfaces in this app on purpose.

Usage:
    python scripts/approve_ad_copy.py list
    python scripts/approve_ad_copy.py show <ad_copy_id>
    python scripts/approve_ad_copy.py approve <ad_copy_id>
    python scripts/approve_ad_copy.py rewrite <ad_copy_id> "<new headline>" "<new body>"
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
from app.models.ad_copy import AdCopy, AdCopyComplianceStatus
from app.repositories import ad_copy_repo, product_repo
from app.services.ad_copy_filter import check_ad_copy_compliance


async def _list_pending() -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            pending = await ad_copy_repo.list_pending_review(session, limit=500)
    finally:
        await engine.dispose()

    if not pending:
        print("No ad copy currently held for review.")
        return

    print(f"{'id':<8} {'product_id':<12} {'compliance':<12} headline")
    for entry in pending:
        print(f"{entry.id:<8} {entry.product_id:<12} {entry.compliance_status.value:<12} {entry.headline}")
    print(f"\n{len(pending)} ad copy draft(s) held. Inspect one before deciding:")
    print(f"    python {sys.argv[0]} show <ad_copy_id>")


async def _show_ad_copy(ad_copy_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            entry = await session.get(AdCopy, ad_copy_id)
            product = await product_repo.get_by_id(session, entry.product_id) if entry else None
    finally:
        await engine.dispose()

    if entry is None:
        print(f"ad_copy_id={ad_copy_id} not found")
        return

    print(f"ad_copy_id:         {entry.id}")
    print(f"product_id:         {entry.product_id}")
    print(f"compliance_status:  {entry.compliance_status.value}")
    print(f"rewrite_attempts:   {entry.rewrite_attempts}")
    print(f"requires_full_review: {'yes' if entry.requires_full_review else 'no'}")
    print(f"reviewed_at:        {entry.reviewed_at or '(not yet reviewed)'}")
    if product is not None:
        print(f"product category:  {product.category.value}")
        print(f"product title:      {product.title}")
    print(f"\n--- AI-generated ad copy ---")
    print(f"headline:           {entry.headline}")
    print(f"body:               {entry.body}")
    print(f"\nDecide with:")
    if entry.compliance_status == AdCopyComplianceStatus.NEEDS_REVIEW:
        print(f'    python {sys.argv[0]} rewrite {entry.id} "<new headline>" "<new body>"')
    else:
        print(f"    python {sys.argv[0]} approve {entry.id}")


async def _approve_ad_copy(ad_copy_id: int) -> str:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                entry = await session.get(AdCopy, ad_copy_id)
                if entry is None:
                    return f"ad_copy_id={ad_copy_id} not found"
                if entry.compliance_status == AdCopyComplianceStatus.NEEDS_REVIEW:
                    return (
                        f"ad_copy_id={ad_copy_id} still violates the keyword filter -- approving it as-is "
                        f"would defeat that filter. Use: rewrite {ad_copy_id} \"<new headline>\" \"<new body>\""
                    )
                if not entry.requires_full_review:
                    return f"ad_copy_id={ad_copy_id} does not require review -- nothing to approve"
                if entry.reviewed_at is not None:
                    return f"ad_copy_id={ad_copy_id} was already reviewed at {entry.reviewed_at}"

                await ad_copy_repo.mark_reviewed(session, entry)
                return f"ad_copy_id={ad_copy_id} approved and marked reviewed"
            finally:
                await session.commit()
    finally:
        await engine.dispose()


async def _rewrite_ad_copy(ad_copy_id: int, *, headline: str, body: str) -> str:
    """
    Resolves a `NEEDS_REVIEW` draft: a human writes replacement copy
    (per the model's own docstring, "a human must write this one") --
    re-checked against the same keyword filter the automated rewrite
    loop uses, so a still-violating human submission is refused rather
    than silently saved, same as the automated path never persists a
    still-violating draft as COMPLIANT.
    """
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                entry = await session.get(AdCopy, ad_copy_id)
                if entry is None:
                    return f"ad_copy_id={ad_copy_id} not found"
                if entry.reviewed_at is not None:
                    return f"ad_copy_id={ad_copy_id} was already reviewed at {entry.reviewed_at}"

                result = check_ad_copy_compliance(headline=headline, body=body)
                if not result.passed:
                    return (
                        f"ad_copy_id={ad_copy_id} rewrite still contains a restricted term "
                        f"({result.matched_keyword!r}) -- not saved, try again"
                    )

                await ad_copy_repo.rewrite_and_mark_reviewed(
                    session, entry, headline=headline, body=body, compliance_status=AdCopyComplianceStatus.COMPLIANT
                )
                return f"ad_copy_id={ad_copy_id} rewritten and marked reviewed"
            finally:
                await session.commit()
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="list every regulated-category ad copy draft currently held for review")

    show_parser = subparsers.add_parser("show", help="show a held ad copy draft's full content before deciding")
    show_parser.add_argument("ad_copy_id", type=int)

    approve_parser = subparsers.add_parser("approve", help="approve a held ad copy draft as reviewed")
    approve_parser.add_argument("ad_copy_id", type=int)

    rewrite_parser = subparsers.add_parser(
        "rewrite", help="submit replacement headline/body for a draft that still violates the keyword filter"
    )
    rewrite_parser.add_argument("ad_copy_id", type=int)
    rewrite_parser.add_argument("headline")
    rewrite_parser.add_argument("body")

    args = parser.parse_args()

    if args.command == "list":
        asyncio.run(_list_pending())
    elif args.command == "show":
        asyncio.run(_show_ad_copy(args.ad_copy_id))
    elif args.command == "rewrite":
        result = asyncio.run(_rewrite_ad_copy(args.ad_copy_id, headline=args.headline, body=args.body))
        print(result)
    else:
        result = asyncio.run(_approve_ad_copy(args.ad_copy_id))
        print(result)


if __name__ == "__main__":
    main()
