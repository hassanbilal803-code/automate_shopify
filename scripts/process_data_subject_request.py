#!/usr/bin/env python3
"""
P0.4 [CRITICAL] / Day 1: on-demand data subject request (DSR) fulfillment.

Deliberately a CLI script, not an HTTP endpoint -- same reasoning as
scripts/business_dashboard.py: Day 29's RBAC review found zero
admin-facing HTTP surfaces in this app on purpose, and an unauthenticated
"erase anyone's data" or "export anyone's data" HTTP route would be a
far worse mistake than a dashboard read. The public-facing intake *form*
a real customer submits a request through still needs a real storefront
(Day 1, BLOCKED-ON-HUMAN #5) -- this is the fulfillment step a human
operator runs once a request comes in through whatever channel exists
today (support email, etc.), not the intake form itself.

Usage:
    python scripts/process_data_subject_request.py <phone> --mode=export
    python scripts/process_data_subject_request.py <phone> --mode=erase
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# Running this file directly puts only `scripts/` on sys.path, not the
# project root -- `import app` would fail. See business_dashboard.py's
# identical comment.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.services import dsr_orchestration


async def _run_erase(phone: str) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                result = await dsr_orchestration.fulfill_erasure_request(session, phone=phone)
            finally:
                await session.commit()
    finally:
        await engine.dispose()

    print(f"Erasure request for {result.normalized_phone}:")
    for outcome in result.order_outcomes:
        if outcome.erased:
            print(f"  order {outcome.shopify_order_id}: ERASED")
        else:
            print(f"  order {outcome.shopify_order_id}: NOT erased -- {outcome.reason}")
    print(f"  WhatsApp transcript messages deleted: {result.whatsapp_messages_deleted}")

    if result.any_orders_refused:
        print(
            "\nACTION NEEDED: one or more orders could not be erased because they're "
            "still active. Follow up once they reach a terminal status (fulfilled/"
            "cancelled/RTO), then re-run this same command."
        )


async def _run_export(phone: str) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            data = await dsr_orchestration.fulfill_export_request(session, phone=phone)
    finally:
        await engine.dispose()

    print(json.dumps(data, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phone", help="the data subject's phone number, any common format")
    parser.add_argument("--mode", choices=["export", "erase"], required=True)
    args = parser.parse_args()

    if args.mode == "export":
        asyncio.run(_run_export(args.phone))
    else:
        asyncio.run(_run_erase(args.phone))


if __name__ == "__main__":
    main()
