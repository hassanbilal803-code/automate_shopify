"""
Pricing formulas (Day 3 international margin floor, Day 9 domestic
pricing engine).

Uses Decimal throughout, never float. Float arithmetic on money silently
introduces cent/PKR-level rounding drift (0.1 + 0.2 != 0.3) that compounds
across thousands of orders — exactly the kind of bug the roadmap's
production bar exists to catch before it reaches a live formula.

Constants are injected rather than hardcoded so Settings (env-driven) is
the single source of truth and the FX-exposure operational rule
(recheck multipliers monthly) has one place to change.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def calculate_international_price(
    raw_cost: Decimal,
    *,
    cost_multiplier: Decimal = Decimal("3.0"),
    flat_fee: Decimal = Decimal("4.99"),
) -> Decimal:
    """
    Day 3 margin floor: M_int = (C_raw * multiplier) + flat_fee.
    Returned value is the MINIMUM acceptable listing price — callers must
    never publish below this, only at or above it.
    """
    if raw_cost < 0:
        raise ValueError("raw_cost cannot be negative")

    price = (raw_cost * cost_multiplier) + flat_fee
    return price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def round_to_nearest_pkr_increment(value: Decimal, increment: Decimal = Decimal("50")) -> Decimal:
    """
    Rounds to the nearest PKR increment (default 50), half rounds up —
    e.g. 1025 -> 1050, 1024 -> 1000.
    """
    if increment <= 0:
        raise ValueError("increment must be positive")

    quotient = (value / increment).to_integral_value(rounding=ROUND_HALF_UP)
    return (quotient * increment).quantize(Decimal("1"))


def calculate_domestic_price(
    cost: Decimal,
    courier_fee: Decimal,
    *,
    cost_multiplier: Decimal = Decimal("2.2"),
    rto_penalty_buffer: Decimal = Decimal("250"),
    rounding_increment: Decimal = Decimal("50"),
) -> Decimal:
    """
    Day 9: Price = (Cost * multiplier) + courier_fee + RTO buffer,
    rounded to the nearest PKR increment.
    """
    if cost < 0 or courier_fee < 0:
        raise ValueError("cost and courier_fee cannot be negative")

    raw_price = (cost * cost_multiplier) + courier_fee + rto_penalty_buffer
    return round_to_nearest_pkr_increment(raw_price, rounding_increment)
