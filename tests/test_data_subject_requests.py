"""Unit tests for the pure-logic Day 1/P0.4 DSR erasure decision."""
from __future__ import annotations

import pytest

from app.models.order import OrderStatus
from app.services.data_subject_requests import decide_order_erasure


@pytest.mark.parametrize("status", [OrderStatus.FULFILLED, OrderStatus.CANCELLED, OrderStatus.RTO])
def test_terminal_orders_are_erased(status):
    outcome = decide_order_erasure(order_id=1, shopify_order_id="900", status=status)
    assert outcome.erased is True
    assert outcome.reason is None


@pytest.mark.parametrize(
    "status", [OrderStatus.PENDING_CONFIRMATION, OrderStatus.CONFIRMED, OrderStatus.HIGH_RISK_HOLD]
)
def test_active_orders_are_refused_with_reason(status):
    outcome = decide_order_erasure(order_id=1, shopify_order_id="900", status=status)
    assert outcome.erased is False
    assert outcome.reason is not None
    assert status.value in outcome.reason


def test_outcome_carries_the_order_identifiers():
    outcome = decide_order_erasure(order_id=42, shopify_order_id="900123", status=OrderStatus.FULFILLED)
    assert outcome.order_id == 42
    assert outcome.shopify_order_id == "900123"
