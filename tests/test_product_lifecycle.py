"""Tests app.services.product_lifecycle's pure underperformance logic (no I/O)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services.product_lifecycle import is_underperforming


def _now() -> datetime:
    return datetime(2026, 7, 13, tzinfo=timezone.utc)


class TestIsUnderperforming:
    def test_too_new_to_judge_is_not_underperforming_even_with_zero_orders(self):
        created_at = _now() - timedelta(days=5)
        assert (
            is_underperforming(
                created_at=created_at, order_count=0, now=_now(), min_review_age_days=14, min_orders_required=1
            )
            is False
        )

    def test_at_exact_review_age_with_zero_orders_is_underperforming(self):
        created_at = _now() - timedelta(days=14)
        assert (
            is_underperforming(
                created_at=created_at, order_count=0, now=_now(), min_review_age_days=14, min_orders_required=1
            )
            is True
        )

    def test_old_enough_with_enough_orders_is_not_underperforming(self):
        created_at = _now() - timedelta(days=30)
        assert (
            is_underperforming(
                created_at=created_at, order_count=3, now=_now(), min_review_age_days=14, min_orders_required=1
            )
            is False
        )

    def test_old_enough_but_below_required_order_count_is_underperforming(self):
        created_at = _now() - timedelta(days=30)
        assert (
            is_underperforming(
                created_at=created_at, order_count=1, now=_now(), min_review_age_days=14, min_orders_required=3
            )
            is True
        )

    def test_custom_thresholds_are_respected(self):
        created_at = _now() - timedelta(days=8)
        assert (
            is_underperforming(
                created_at=created_at, order_count=0, now=_now(), min_review_age_days=7, min_orders_required=1
            )
            is True
        )
