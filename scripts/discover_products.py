#!/usr/bin/env python3
"""
Module 1 (autonomous product discovery), user's explicit ask: run one real
discovery sweep and be asked how many trending products this specific run
should find and publish, instead of only ever using the one fixed default
(`PRODUCT_DISCOVERY_MAX_NEW_PRODUCTS_PER_RUN`, still what Celery beat's
scheduled sweep uses every 45 minutes regardless of this script).

Only *creates and enqueues* products -- actually enriching/pricing/
publishing each one still needs a real Celery worker running
(`celery -A app.core.celery_app worker`), same as every other entry point
into this pipeline. This script does not start one for you.

Usage:
    python scripts/discover_products.py                 # asks interactively
    python scripts/discover_products.py --count 5        # skips the prompt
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

from app.core.config import get_settings
from app.tasks.product_discovery_tasks import _discover_trending_products_async


def _prompt_for_count(default: int) -> int:
    raw = input(f"How many trending products should the AI find and publish this run? [{default}]: ").strip()
    if not raw:
        return default
    try:
        count = int(raw)
    except ValueError:
        print(f"'{raw}' isn't a whole number -- using the default of {default}.")
        return default
    if count <= 0:
        print(f"Must be at least 1 -- using the default of {default}.")
        return default
    return count


async def _run(count: int) -> None:
    print(f"Running discovery, capped at {count} new product(s) this run...")
    accepted_counts = await _discover_trending_products_async(max_new_products=count)

    total = sum(accepted_counts.values())
    if total == 0:
        print("No candidates cleared the score/rejection thresholds this run -- nothing created.")
        print("(Check which providers actually ran: only ones with configured credentials, plus")
        print(" Google Trends and AI web-search if enabled, ever participate. See .env.example.)")
        return

    print(f"\nCreated and enqueued {total} product(s):")
    for provider_name, count_for_provider in accepted_counts.items():
        if count_for_provider:
            print(f"  {provider_name}: {count_for_provider}")

    print(
        "\nThese are enqueued for enrichment/pricing/publish now -- make sure a real Celery "
        "worker is running (`celery -A app.core.celery_app worker`) or they'll just sit at "
        "pending_enrichment. Regulated-category and randomly-sampled products will hold for "
        "human review instead of auto-publishing -- check with:"
    )
    print("    python scripts/approve_reviewed_product.py list")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="how many trending products to find and publish this run (skips the interactive prompt)",
    )
    args = parser.parse_args()

    if args.count is not None:
        if args.count <= 0:
            parser.error("--count must be at least 1")
        count = args.count
    else:
        default = get_settings().product_discovery_max_new_products_per_run
        count = _prompt_for_count(default)

    asyncio.run(_run(count))


if __name__ == "__main__":
    main()
