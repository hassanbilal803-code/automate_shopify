"""
Day 30 [HARDENING]: business operations dashboard, the credential-free
half. Orders and RTO rate are computed from real Postgres data (via
app/repositories/dashboard_repo.py); ROAS and chargeback rate need Day
19/21 ad-account and Day 5 payment data that don't exist yet, and the
actual cash float needs a real bank account (BLOCKED-ON-HUMAN #2) --
all three are reported as an explicit, reasoned `Metric(value=None, ...)`
rather than a fabricated 0 or a silently-omitted field, the same
convention already used for `estimated_net_profit` in
app/services/split_shipment.py.

Pure logic, no I/O -- same rationale as every other services/ module
here: the aggregation queries live in the repository layer, this module
just turns raw counts into a reasoned snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class Metric:
    value: Decimal | None
    unavailable_reason: str | None = None

    @property
    def is_available(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class DashboardSnapshot:
    order_counts_by_status: dict[str, int]
    total_orders: int
    rto_rate: Metric
    roas: Metric
    chargeback_rate: Metric
    cash_float_minimum_usd: Decimal
    cash_float_actual_usd: Metric
    recent_alert_counts_by_severity: dict[str, int] = field(default_factory=dict)


def calculate_rto_rate(order_status_counts: dict[str, int]) -> Metric:
    """
    RTO rate = RTO orders / (confirmed + fulfilled + RTO) -- the
    denominator is orders that got past customer confirmation and were
    therefore courier-eligible, not every order ever created. A
    still-pending, cancelled, or high-risk-hold order was never shipped,
    so including it would dilute the rate with orders that could never
    have come back RTO in the first place.
    """
    confirmed = order_status_counts.get("confirmed", 0)
    fulfilled = order_status_counts.get("fulfilled", 0)
    rto = order_status_counts.get("rto", 0)
    denominator = confirmed + fulfilled + rto

    if denominator == 0:
        return Metric(value=None, unavailable_reason="no confirmed/fulfilled/RTO orders yet")

    rate = (Decimal(rto) / Decimal(denominator)).quantize(Decimal("0.0001"))
    return Metric(value=rate)


def build_dashboard_snapshot(
    *,
    order_status_counts: dict[str, int],
    recent_alert_counts_by_severity: dict[str, int],
    cash_float_minimum_usd: Decimal,
) -> DashboardSnapshot:
    total_orders = sum(order_status_counts.values())

    return DashboardSnapshot(
        order_counts_by_status=order_status_counts,
        total_orders=total_orders,
        rto_rate=calculate_rto_rate(order_status_counts),
        roas=Metric(
            value=None,
            unavailable_reason="Day 19/21 ad-network integration not yet built (#11 BLOCKED-ON-HUMAN)",
        ),
        chargeback_rate=Metric(
            value=None,
            unavailable_reason="Day 5 checkout/payments not yet built (#8 BLOCKED-ON-HUMAN)",
        ),
        cash_float_minimum_usd=cash_float_minimum_usd,
        cash_float_actual_usd=Metric(
            value=None,
            unavailable_reason="no real bank account exists yet (#2 BLOCKED-ON-HUMAN)",
        ),
        recent_alert_counts_by_severity=recent_alert_counts_by_severity,
    )
