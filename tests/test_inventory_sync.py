"""Unit tests for the pure-logic Day 11 inventory sync decisions."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.schemas.enrichment import MarketLocale
from app.services.inventory_sync import (
    InventorySyncDecision,
    SupplierSnapshot,
    decide_inventory_sync,
    decide_should_failover_to_backup,
)


def _snapshot(cost: str, stock: int, currency: str = "USD") -> SupplierSnapshot:
    return SupplierSnapshot(cost=Decimal(cost), stock_quantity=stock, currency=currency)


def test_international_price_recomputed_from_new_cost():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", 50),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    # (10 * 3.0) + 4.99 = 34.99 -- cost unchanged, price unchanged.
    assert decision.new_listed_price == Decimal("34.99")
    assert decision.price_changed is False


def test_international_price_changes_when_cost_rises():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("12.00", 50),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    # (12 * 3.0) + 4.99 = 40.99
    assert decision.new_listed_price == Decimal("40.99")
    assert decision.price_changed is True


def test_domestic_price_recomputed_with_courier_fee_and_rto_buffer():
    decision = decide_inventory_sync(
        market=MarketLocale.PAKISTAN_DOMESTIC,
        snapshot=_snapshot("1000", 20, currency="PKR"),
        current_listed_price=Decimal("2650"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    # (1000 * 2.2) + 200 + 250 = 2650, rounded to nearest 50 -> 2650.
    assert decision.new_listed_price == Decimal("2650")
    assert decision.price_changed is False


def test_unpriced_product_stays_unpriced():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", 50),
        current_listed_price=None,
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.new_listed_price is None
    assert decision.price_changed is False


def test_zero_stock_marks_out_of_stock_and_flags_change():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", 0),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.is_in_stock is False
    assert decision.stock_status_changed is True


def test_negative_stock_correction_also_marks_out_of_stock():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", -3),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.is_in_stock is False


def test_restock_flips_back_in_stock_and_flags_change():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", 15),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=False,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.is_in_stock is True
    assert decision.stock_status_changed is True


def test_unchanged_stock_status_reports_no_change():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("10.00", 15),
        current_listed_price=Decimal("34.99"),
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.stock_status_changed is False


def test_new_raw_cost_always_reflects_the_supplier_snapshot():
    decision = decide_inventory_sync(
        market=MarketLocale.INTERNATIONAL,
        snapshot=_snapshot("15.50", 15),
        current_listed_price=None,
        current_is_in_stock=True,
        domestic_courier_fee=Decimal("200"),
    )
    assert decision.new_raw_cost == Decimal("15.50")


def test_failover_triggers_at_the_threshold_inclusive():
    assert decide_should_failover_to_backup(3, max_consecutive_failures=3) is True
    assert decide_should_failover_to_backup(2, max_consecutive_failures=3) is False
    assert decide_should_failover_to_backup(4, max_consecutive_failures=3) is True


def test_failover_threshold_must_be_positive():
    with pytest.raises(ValueError):
        decide_should_failover_to_backup(1, max_consecutive_failures=0)
