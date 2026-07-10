"""
Day 11: pure decision logic for the real-time inventory & price sync
daemon. Given a fresh snapshot from the supplier API (fetched by
app/integrations/supplier_client.py) and the product's current stored
state, decides the new listed price, whether the product is in stock,
and when to fail over to the backup supplier. No I/O here, same
rationale as every other services/ module -- fully unit-testable
without mocking Redis/Postgres/httpx.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.schemas.enrichment import MarketLocale
from app.services.guardrails import should_pause_ad_set_for_stockout
from app.services.pricing import calculate_domestic_price, calculate_international_price


@dataclass(frozen=True)
class SupplierSnapshot:
    cost: Decimal
    stock_quantity: int
    currency: str


@dataclass(frozen=True)
class InventorySyncDecision:
    new_raw_cost: Decimal
    new_listed_price: Decimal | None  # None if the product has no price yet (still pending enrichment)
    is_in_stock: bool
    price_changed: bool
    stock_status_changed: bool


def decide_inventory_sync(
    *,
    market: MarketLocale,
    snapshot: SupplierSnapshot,
    current_listed_price: Decimal | None,
    current_is_in_stock: bool,
    domestic_courier_fee: Decimal,
    international_cost_multiplier: Decimal = Decimal("3.0"),
    international_flat_fee: Decimal = Decimal("4.99"),
    domestic_cost_multiplier: Decimal = Decimal("2.2"),
    domestic_rto_buffer: Decimal = Decimal("250"),
    domestic_rounding_increment: Decimal = Decimal("50"),
) -> InventorySyncDecision:
    """
    Recomputes the listed price from the supplier's latest cost using
    the same Day 3/Day 9 pricing formulas already used at initial
    publish time, so a supplier cost change (either direction) is
    reflected on the next sync cycle instead of only at initial listing.
    `current_listed_price=None` (product never priced -- e.g. still
    pending enrichment) passes through unpriced; the daemon has nothing
    on Shopify to update yet for that product.

    In-stock uses the same `<= 0` threshold as Day 20's ad circuit
    breaker (`should_pause_ad_set_for_stockout`) rather than a separate
    `== 0` check, so a corrective negative adjustment (an oversell
    correction) is treated as out-of-stock here too, consistently.
    """
    is_in_stock = not should_pause_ad_set_for_stockout(snapshot.stock_quantity)

    if current_listed_price is None:
        new_listed_price = None
    elif market == MarketLocale.INTERNATIONAL:
        new_listed_price = calculate_international_price(
            snapshot.cost, cost_multiplier=international_cost_multiplier, flat_fee=international_flat_fee
        )
    else:
        new_listed_price = calculate_domestic_price(
            snapshot.cost,
            domestic_courier_fee,
            cost_multiplier=domestic_cost_multiplier,
            rto_penalty_buffer=domestic_rto_buffer,
            rounding_increment=domestic_rounding_increment,
        )

    return InventorySyncDecision(
        new_raw_cost=snapshot.cost,
        new_listed_price=new_listed_price,
        is_in_stock=is_in_stock,
        price_changed=new_listed_price is not None and new_listed_price != current_listed_price,
        stock_status_changed=is_in_stock != current_is_in_stock,
    )


def decide_should_failover_to_backup(consecutive_failures: int, *, max_consecutive_failures: int) -> bool:
    """
    Day 11: after this many consecutive failed syncs against the current
    supplier, the caller should switch `supplier_source` to the backup
    (Day 3 [HIGH] secondary global supplier, e.g. Zendrop/CJ). `>=` so
    hitting the ceiling exactly triggers it -- the same ceiling-inclusive
    convention as `should_halt_for_spend_cap` in guardrails.py.

    Only meaningful when the product is currently on the primary
    supplier; a product already on backup that keeps failing has no
    third supplier to fail over to -- the caller should surface that as
    an operational alert instead of calling this again.
    """
    if max_consecutive_failures <= 0:
        raise ValueError("max_consecutive_failures must be positive")
    return consecutive_failures >= max_consecutive_failures
