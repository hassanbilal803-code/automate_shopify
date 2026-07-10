#!/usr/bin/env python3
"""
Day 14 [HIGH]: the "(not yet built) human support dashboard" flagged in
WhatsAppMessageLog's own docstring -- every inbound reply the classifier
couldn't confidently resolve gets `routed_to_human` set and logged, but
until now nothing ever surfaced those rows or let a human act on them.

Lists orders whose most recent classified reply was ambiguous and are
still awaiting resolution, and lets a reviewer manually confirm/cancel
one after determining the customer's actual intent (e.g. by phone) --
firing the exact same downstream effects (ack send, waybill booking on
confirm) the automated path would have.

Deliberately a CLI script, not an HTTP endpoint -- same reasoning as
scripts/approve_reviewed_product.py: Day 29's RBAC review found zero
admin-facing HTTP surfaces in this app on purpose.

Usage:
    python scripts/whatsapp_human_queue.py list
    python scripts/whatsapp_human_queue.py resolve <order_id> confirm
    python scripts/whatsapp_human_queue.py resolve <order_id> cancel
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
from app.repositories import whatsapp_repo
from app.tasks.whatsapp_tasks import resolve_human_reviewed_order_async


async def _list_pending() -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            pending = await whatsapp_repo.list_pending_human_review(session, limit=500)
    finally:
        await engine.dispose()

    if not pending:
        print("No WhatsApp replies currently awaiting human review.")
        return

    print(f"{'order_id':<10} {'phone':<18} {'confidence':<12} {'received':<26} body")
    for entry in pending:
        confidence = f"{entry.confidence:.2f}" if entry.confidence is not None else "n/a"
        print(
            f"{entry.order_id!s:<10} {entry.phone:<18} {confidence:<12} "
            f"{entry.created_at.isoformat():<26} {entry.body}"
        )
    print(f"\n{len(pending)} reply(ies) awaiting review. Resolve one after determining intent:")
    print(f"    python {sys.argv[0]} resolve <order_id> confirm")
    print(f"    python {sys.argv[0]} resolve <order_id> cancel")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="list every order awaiting human review of an ambiguous WhatsApp reply")

    resolve_parser = subparsers.add_parser(
        "resolve", help="manually confirm or cancel an order after determining the customer's actual intent"
    )
    resolve_parser.add_argument("order_id", type=int)
    resolve_parser.add_argument("action", choices=["confirm", "cancel"])

    args = parser.parse_args()

    if args.command == "list":
        asyncio.run(_list_pending())
    else:
        action = "confirm_order" if args.action == "confirm" else "cancel_order"
        result = asyncio.run(resolve_human_reviewed_order_async(args.order_id, action=action))
        print(result)


if __name__ == "__main__":
    main()
