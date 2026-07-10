"""Unit tests for the pure-logic Day 30 dashboard snapshot builder."""
from __future__ import annotations

from decimal import Decimal

from app.services.dashboard import Metric, build_dashboard_snapshot, calculate_rto_rate


class TestCalculateRtoRate:
    def test_no_shippable_orders_is_unavailable(self):
        metric = calculate_rto_rate({"pending_confirmation": 5, "cancelled": 2})
        assert metric.value is None
        assert metric.is_available is False
        assert "no confirmed/fulfilled/rto" in metric.unavailable_reason.lower()

    def test_zero_rto_among_shippable_orders(self):
        metric = calculate_rto_rate({"confirmed": 3, "fulfilled": 7, "rto": 0})
        assert metric.value == Decimal("0.0000")

    def test_all_rto_is_one(self):
        metric = calculate_rto_rate({"rto": 5})
        assert metric.value == Decimal("1.0000")

    def test_typical_mixed_rate(self):
        # 2 RTO out of (10 confirmed + 8 fulfilled + 2 rto) = 2/20 = 0.10
        metric = calculate_rto_rate({"confirmed": 10, "fulfilled": 8, "rto": 2})
        assert metric.value == Decimal("0.1000")

    def test_pending_and_cancelled_orders_do_not_affect_denominator(self):
        with_noise = calculate_rto_rate(
            {"confirmed": 10, "fulfilled": 8, "rto": 2, "pending_confirmation": 100, "cancelled": 100}
        )
        without_noise = calculate_rto_rate({"confirmed": 10, "fulfilled": 8, "rto": 2})
        assert with_noise.value == without_noise.value


class TestBuildDashboardSnapshot:
    def test_total_orders_sums_all_statuses(self):
        snapshot = build_dashboard_snapshot(
            order_status_counts={"confirmed": 3, "fulfilled": 2, "rto": 1, "cancelled": 4},
            recent_alert_counts_by_severity={},
            cash_float_minimum_usd=Decimal("500"),
        )
        assert snapshot.total_orders == 10

    def test_roas_chargeback_and_cash_float_are_explicit_placeholders(self):
        snapshot = build_dashboard_snapshot(
            order_status_counts={},
            recent_alert_counts_by_severity={},
            cash_float_minimum_usd=Decimal("500"),
        )
        assert snapshot.roas == Metric(value=None, unavailable_reason=snapshot.roas.unavailable_reason)
        assert not snapshot.roas.is_available
        assert "BLOCKED-ON-HUMAN" in snapshot.roas.unavailable_reason

        assert not snapshot.chargeback_rate.is_available
        assert "BLOCKED-ON-HUMAN" in snapshot.chargeback_rate.unavailable_reason

        assert not snapshot.cash_float_actual_usd.is_available
        assert "BLOCKED-ON-HUMAN" in snapshot.cash_float_actual_usd.unavailable_reason

    def test_cash_float_minimum_is_reported_even_though_actual_is_not(self):
        snapshot = build_dashboard_snapshot(
            order_status_counts={},
            recent_alert_counts_by_severity={},
            cash_float_minimum_usd=Decimal("500"),
        )
        assert snapshot.cash_float_minimum_usd == Decimal("500")

    def test_alert_counts_pass_through_unchanged(self):
        snapshot = build_dashboard_snapshot(
            order_status_counts={},
            recent_alert_counts_by_severity={"critical": 2, "warning": 5},
            cash_float_minimum_usd=Decimal("500"),
        )
        assert snapshot.recent_alert_counts_by_severity == {"critical": 2, "warning": 5}

    def test_rto_rate_is_included_and_correct(self):
        snapshot = build_dashboard_snapshot(
            order_status_counts={"confirmed": 10, "fulfilled": 8, "rto": 2},
            recent_alert_counts_by_severity={},
            cash_float_minimum_usd=Decimal("500"),
        )
        assert snapshot.rto_rate.value == Decimal("0.1000")
