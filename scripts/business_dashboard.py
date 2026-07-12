#!/usr/bin/env python3
"""
Day 30 [HARDENING]: business operations dashboard, the credential-free
half. Prints orders-by-status, RTO rate, recent guardrail alert counts,
and the Operational Rules cash-float minimum -- with ROAS, chargeback
rate, and the *actual* cash float explicitly reported as unavailable
(with why) rather than a fabricated number, since none of that data
exists yet.

Deliberately a CLI script, not an HTTP endpoint: Day 29's RBAC review
found zero admin-facing HTTP surfaces in this app, on purpose, because
no admin-auth story exists yet (see app/services/rto_financial.py's
docstring for the same reasoning applied to RTO-marking). Exposing
internal business metrics over HTTP without auth would undo that. Run
this directly wherever you have DB access:

    python scripts/business_dashboard.py
    python scripts/business_dashboard.py alerts
    python scripts/business_dashboard.py discovery
    python scripts/business_dashboard.py supplier-orders
    python scripts/business_dashboard.py failed-jobs
    python scripts/business_dashboard.py ai-usage
    python scripts/business_dashboard.py whatsapp
    python scripts/business_dashboard.py workers
    python scripts/business_dashboard.py metafield-quality

Once a real admin-auth story exists, the aggregation logic this script
calls (app/services/dashboard.py, app/repositories/dashboard_repo.py)
is ready to back a real HTTP dashboard endpoint without any changes.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

# Running this file directly (`python scripts/business_dashboard.py`)
# puts only `scripts/` on sys.path, not the project root -- `import app`
# would fail. `python -m scripts.business_dashboard` doesn't have this
# problem, but this covers the more commonly-typed invocation too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.ai.spend_tracker import get_today_spend
from app.core.config import get_settings
from app.repositories import dashboard_repo, guardrail_alert_repo, product_attribute_repo, whatsapp_repo
from app.services.dashboard import DashboardSnapshot, Metric, build_dashboard_snapshot

ALERT_WINDOW = timedelta(days=7)
DISCOVERY_WINDOW = timedelta(days=1)
SUPPLIER_ORDER_WINDOW = timedelta(days=1)
WHATSAPP_WINDOW = timedelta(days=1)


async def _fetch_snapshot() -> DashboardSnapshot:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            order_status_counts = await dashboard_repo.count_orders_by_status(session)
            alert_counts = await dashboard_repo.count_recent_alerts_by_severity(
                session, since=datetime.now(timezone.utc) - ALERT_WINDOW
            )
    finally:
        await engine.dispose()

    return build_dashboard_snapshot(
        order_status_counts=order_status_counts,
        recent_alert_counts_by_severity=alert_counts,
        cash_float_minimum_usd=Decimal(str(settings.global_ad_account_min_float_usd)),
    )


def _format_metric(metric: Metric) -> str:
    if metric.is_available:
        return str(metric.value)
    return f"unavailable ({metric.unavailable_reason})"


def _print_snapshot(snapshot: DashboardSnapshot) -> None:
    print("=" * 60)
    print("Business Operations Dashboard")
    print("=" * 60)

    print("\nOrders by status:")
    if snapshot.order_counts_by_status:
        for status, count in sorted(snapshot.order_counts_by_status.items()):
            print(f"  {status:<25} {count}")
    else:
        print("  (no orders yet)")
    print(f"  {'TOTAL':<25} {snapshot.total_orders}")

    print(f"\nRTO rate: {_format_metric(snapshot.rto_rate)}")
    print(f"ROAS: {_format_metric(snapshot.roas)}")
    print(f"Chargeback rate: {_format_metric(snapshot.chargeback_rate)}")

    print(f"\nCash float (Operational Rules minimum): ${snapshot.cash_float_minimum_usd}")
    print(f"Cash float (actual): {_format_metric(snapshot.cash_float_actual_usd)}")

    print(f"\nGuardrail alerts (last {ALERT_WINDOW.days}d):")
    if snapshot.recent_alert_counts_by_severity:
        for severity, count in sorted(snapshot.recent_alert_counts_by_severity.items()):
            print(f"  {severity:<25} {count}")
    else:
        print("  (none fired)")

    print("=" * 60)


async def _fetch_recent_alerts(limit: int) -> list:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await guardrail_alert_repo.list_recent(session, limit=limit)
    finally:
        await engine.dispose()


def _print_recent_alerts(alerts: list) -> None:
    """
    Day 30 / Day 26: the counts printed by the main snapshot (`Guardrail
    alerts (last Nd): CRITICAL 2`) say *that* something fired, not *what*
    -- this is the detail view a human actually needs to investigate one,
    reusing guardrail_alert_repo.list_recent, which existed as a "Day 30
    seed" but was never wired into this script until now.
    """
    print("=" * 60)
    print("Recent Guardrail Alerts")
    print("=" * 60)

    if not alerts:
        print("\n(none recorded)")
        print("=" * 60)
        return

    for alert in alerts:
        print(f"\nid:        {alert.id}")
        print(f"when:      {alert.created_at.isoformat()}")
        print(f"severity:  {alert.severity.value}")
        print(f"name:      {alert.name}")
        print(f"message:   {alert.message}")
        if alert.context:
            print(f"context:   {alert.context}")
    print("=" * 60)


async def _fetch_discovery_counts() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await dashboard_repo.count_recent_discovered_products_by_origin(
                session, since=datetime.now(timezone.utc) - DISCOVERY_WINDOW
            )
    finally:
        await engine.dispose()


def _print_discovery_counts(counts: dict[str, int]) -> None:
    """
    Module 1 (autonomous product discovery). Deliberately reports
    *accepted* candidates only, by provider -- a rejected or below-
    threshold candidate never becomes a Product row in this phase (see
    app.tasks.product_discovery_tasks), so there's no durable "seen" or
    "rejected" count to report yet without fabricating one. Provider-level
    rejection/failure detail is visible via the `alerts` subcommand
    (`product_discovery_provider_failed`) and the worker's structured logs.
    """
    print("=" * 60)
    print(f"Product Discovery (accepted, last {DISCOVERY_WINDOW.days}d)")
    print("=" * 60)

    if not counts:
        print("\n(none accepted in this window)")
    else:
        print()
        for origin, count in sorted(counts.items()):
            print(f"  {origin:<30} {count}")
        print(f"  {'TOTAL':<30} {sum(counts.values())}")

    print(
        "\nNote: only *accepted* candidates are counted -- rejected/"
        "below-threshold candidates aren't persisted anywhere durable "
        "yet. See `alerts` for provider failures."
    )
    print("=" * 60)


async def _fetch_supplier_order_counts() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await dashboard_repo.count_supplier_order_line_items_by_state(
                session, since=datetime.now(timezone.utc) - SUPPLIER_ORDER_WINDOW
            )
    finally:
        await engine.dispose()


def _print_supplier_order_counts(counts: dict[str, int]) -> None:
    """Module 6 extension (supplier order automation)."""
    print("=" * 60)
    print(f"Supplier Orders (touched in last {SUPPLIER_ORDER_WINDOW.days}d)")
    print("=" * 60)
    print(f"\n  {'placed':<20} {counts['placed']}")
    print(f"  {'tracked':<20} {counts['tracked']}")
    print(f"  {'failed':<20} {counts['failed']}")
    print(
        "\nNote: 'placed'/'tracked' overlap (a tracked line item was also "
        "placed) -- these are independent counts, not a funnel. See "
        "`failed-jobs` for the all-time failure backlog."
    )
    print("=" * 60)


async def _fetch_failed_jobs() -> dict[str, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return {
                "products_enrichment_failed": await dashboard_repo.count_enrichment_failed_products(session),
                "products_pending_review": await dashboard_repo.count_pending_review_products(session),
                "ad_copy_pending_review": await dashboard_repo.count_pending_review_ad_copy(session),
                "supplier_order_failures": await dashboard_repo.count_supplier_order_failures(session),
            }
    finally:
        await engine.dispose()


def _print_failed_jobs(counts: dict[str, int]) -> None:
    """
    Day 30 [HARDENING] dashboard extension: all-time backlog counts (not
    windowed) -- a stuck job needs action until it's actually resolved,
    however old. 'pending_review' entries are awaiting a human decision,
    not necessarily broken, but both are exactly the kind of thing this
    subcommand exists to surface so nothing sits invisible.
    """
    print("=" * 60)
    print("Failed / Pending-Review Jobs (all-time backlog)")
    print("=" * 60)
    print(f"\n  {'products enrichment_failed':<35} {counts['products_enrichment_failed']}")
    print(f"  {'products pending review':<35} {counts['products_pending_review']}")
    print(f"  {'ad copy pending review':<35} {counts['ad_copy_pending_review']}")
    print(f"  {'supplier order failures':<35} {counts['supplier_order_failures']}")
    print(
        "\nUse scripts/approve_reviewed_product.py / scripts/approve_ad_copy.py "
        "to act on review-queue entries; see `alerts` for why a supplier order "
        "placement failed."
    )
    print("=" * 60)


async def _fetch_ai_usage() -> tuple[Decimal, Decimal]:
    settings = get_settings()
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        spend = await get_today_spend(redis_client)
    finally:
        await redis_client.aclose()
    return spend, Decimal(str(settings.ai_daily_spend_cap_usd))


def _print_ai_usage(spend: Decimal, cap: Decimal) -> None:
    """Day 8 [CRITICAL] dashboard extension: today's AI provider spend vs. the hard daily cap -- same Redis counter app.ai.spend_tracker enforces against."""
    print("=" * 60)
    print("AI (Gemini) Usage -- today (UTC)")
    print("=" * 60)
    print(f"\n  spend so far: ${spend}")
    print(f"  daily cap:    ${cap}")
    pct = (spend / cap * 100) if cap > 0 else Decimal("0")
    print(f"  utilization:  {pct:.1f}%")
    print("=" * 60)


async def _fetch_metafield_quality() -> dict:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await product_attribute_repo.get_quality_stats(session)
    finally:
        await engine.dispose()


def _print_metafield_quality(stats: dict) -> None:
    """
    AI-Powered Shopify Category Metafields dashboard extension: how much
    of the catalog's Color/Pattern/Material/etc. is actually filled in,
    and from where -- the user's explicit ask for visibility into what
    was filled by real supplier data vs. AI inference vs. still pending
    a human in the review queue (scripts/review_product_attributes.py).
    """
    print("=" * 60)
    print("Metafield Quality (product_attribute_values, all-time)")
    print("=" * 60)
    print(f"\n  {'total attributes recorded':<30} {stats['total_attributes']}")
    print(f"  {'filled from supplier':<30} {stats['filled_from_supplier']}")
    print(f"  {'filled by AI':<30} {stats['filled_by_ai']}")
    print(f"  {'written to Shopify':<30} {stats['written_to_shopify']}")
    print(f"  {'pending human review':<30} {stats['pending_human_review']}")
    avg_confidence = stats["avg_ai_confidence"]
    print(f"  {'avg AI confidence':<30} {f'{avg_confidence * 100:.1f}%' if avg_confidence is not None else 'n/a'}")
    print(
        "\nUse scripts/review_product_attributes.py to act on pending-review rows "
        "(never blocks a product's own publish -- see that script's docstring)."
    )
    print("=" * 60)


async def _fetch_whatsapp_activity() -> tuple[dict[str, int], int, int]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            since = datetime.now(timezone.utc) - WHATSAPP_WINDOW
            by_direction = await whatsapp_repo.count_recent_messages_by_direction(session, since=since)
            routed_to_human = await whatsapp_repo.count_recent_routed_to_human(session, since=since)
            ai_answered = await whatsapp_repo.count_recent_ai_answered(session, since=since)
    finally:
        await engine.dispose()
    return by_direction, routed_to_human, ai_answered


def _print_whatsapp_activity(by_direction: dict[str, int], routed_to_human: int, ai_answered: int) -> None:
    """Day 13/14 dashboard extension, with Module 7's AI-answered count added."""
    print("=" * 60)
    print(f"WhatsApp Activity (last {WHATSAPP_WINDOW.days}d)")
    print("=" * 60)
    if not by_direction:
        print("\n  (no messages in this window)")
    else:
        for direction, count in sorted(by_direction.items()):
            print(f"  {direction:<20} {count}")
    print(f"\n  routed_to_human (currently awaiting a human): {routed_to_human}")
    print(f"  answered_by_ai (Module 7 conversation responder): {ai_answered}")
    print("=" * 60)


def _fetch_worker_status() -> dict:
    """
    Day 30 [HARDENING] dashboard extension: real Celery worker/beat
    visibility via `control.inspect()` -- genuinely buildable without
    any new external account (unlike a full Flower/Prometheus stack),
    since Celery ships this introspection for free over the existing
    Redis broker connection. Degrades honestly (empty dict) if no
    worker is currently running to answer the broadcast, rather than
    hanging or fabricating a status.
    """
    from app.core.celery_app import celery_app

    inspector = celery_app.control.inspect(timeout=2.0)
    return {
        "active": inspector.active() or {},
        "registered": inspector.registered() or {},
    }


def _print_worker_status(status: dict) -> None:
    print("=" * 60)
    print("Background Workers (live Celery inspect)")
    print("=" * 60)

    active = status.get("active") or {}
    registered = status.get("registered") or {}

    if not active and not registered:
        print("\n  (no worker reachable -- is `celery -A app.core.celery_app worker` running?)")
        print("=" * 60)
        return

    for worker_name in sorted(set(active) | set(registered)):
        print(f"\n  worker: {worker_name}")
        active_tasks = active.get(worker_name, [])
        print(f"    active tasks:     {len(active_tasks)}")
        for task in active_tasks:
            print(f"      - {task.get('name', '?')} (id={task.get('id', '?')})")
        print(f"    registered tasks: {len(registered.get(worker_name, []))}")
    print("=" * 60)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("snapshot", help="print the metrics snapshot (default if no subcommand given)")

    alerts_parser = subparsers.add_parser("alerts", help="print the most recent guardrail alerts in full detail")
    alerts_parser.add_argument("--limit", type=int, default=20)

    subparsers.add_parser("discovery", help="print accepted product-discovery counts by provider")
    subparsers.add_parser("supplier-orders", help="print supplier order placement/tracking counts")
    subparsers.add_parser("failed-jobs", help="print the all-time backlog of failed/pending-review jobs")
    subparsers.add_parser("ai-usage", help="print today's AI provider spend vs. the daily cap")
    subparsers.add_parser("whatsapp", help="print recent WhatsApp message activity")
    subparsers.add_parser("workers", help="print live Celery worker/task status")
    subparsers.add_parser("metafield-quality", help="print Shopify category-metafield fill-rate/source/confidence stats")

    args = parser.parse_args()

    if args.command == "alerts":
        alerts = asyncio.run(_fetch_recent_alerts(args.limit))
        _print_recent_alerts(alerts)
    elif args.command == "discovery":
        counts = asyncio.run(_fetch_discovery_counts())
        _print_discovery_counts(counts)
    elif args.command == "supplier-orders":
        counts = asyncio.run(_fetch_supplier_order_counts())
        _print_supplier_order_counts(counts)
    elif args.command == "failed-jobs":
        counts = asyncio.run(_fetch_failed_jobs())
        _print_failed_jobs(counts)
    elif args.command == "ai-usage":
        spend, cap = asyncio.run(_fetch_ai_usage())
        _print_ai_usage(spend, cap)
    elif args.command == "whatsapp":
        by_direction, routed_to_human, ai_answered = asyncio.run(_fetch_whatsapp_activity())
        _print_whatsapp_activity(by_direction, routed_to_human, ai_answered)
    elif args.command == "workers":
        status = _fetch_worker_status()
        _print_worker_status(status)
    elif args.command == "metafield-quality":
        stats = asyncio.run(_fetch_metafield_quality())
        _print_metafield_quality(stats)
    else:
        snapshot = asyncio.run(_fetch_snapshot())
        _print_snapshot(snapshot)


if __name__ == "__main__":
    main()
