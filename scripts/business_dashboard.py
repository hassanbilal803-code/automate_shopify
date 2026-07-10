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

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.repositories import dashboard_repo, guardrail_alert_repo
from app.services.dashboard import DashboardSnapshot, Metric, build_dashboard_snapshot

ALERT_WINDOW = timedelta(days=7)
DISCOVERY_WINDOW = timedelta(days=1)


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("snapshot", help="print the metrics snapshot (default if no subcommand given)")

    alerts_parser = subparsers.add_parser("alerts", help="print the most recent guardrail alerts in full detail")
    alerts_parser.add_argument("--limit", type=int, default=20)

    subparsers.add_parser("discovery", help="print accepted product-discovery counts by provider")

    args = parser.parse_args()

    if args.command == "alerts":
        alerts = asyncio.run(_fetch_recent_alerts(args.limit))
        _print_recent_alerts(alerts)
    elif args.command == "discovery":
        counts = asyncio.run(_fetch_discovery_counts())
        _print_discovery_counts(counts)
    else:
        snapshot = asyncio.run(_fetch_snapshot())
        _print_snapshot(snapshot)


if __name__ == "__main__":
    main()
