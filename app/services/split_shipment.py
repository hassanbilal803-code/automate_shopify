"""
Day 15: Multi-Vendor Inventory & Split-Shipment Router.

Pure logic, no I/O -- same rationale as pricing.py/fraud.py/quality_filters.py.
Shopify already tells us the vendor per line item (no lookup needed), so
grouping is just a partition; the actual point of this module is the
profitability recalculation: an order sourced from N distinct vendors
ships as N separate parcels, and we pay a courier fee *per parcel*, not
per order. A 3-vendor order that looks profitable priced as a single
shipment can be a loss once split three ways -- that's the number this
module exists to surface.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class LineItem:
    source_product_id: str
    vendor: str
    quantity: int
    unit_price: Decimal  # revenue per unit, from the order
    unit_cost: Decimal | None  # from our own Product.raw_cost; None if we don't have that product yet

    @property
    def revenue(self) -> Decimal:
        return self.unit_price * self.quantity

    @property
    def cost(self) -> Decimal | None:
        return None if self.unit_cost is None else self.unit_cost * self.quantity


@dataclass(frozen=True)
class FulfillmentGroup:
    vendor: str
    line_items: tuple[LineItem, ...]

    @property
    def revenue(self) -> Decimal:
        return sum((item.revenue for item in self.line_items), Decimal("0"))

    @property
    def cost(self) -> Decimal | None:
        """None if any line item in this shipment has an unknown cost -- never silently treat unknown as zero."""
        costs = [item.cost for item in self.line_items]
        if any(c is None for c in costs):
            return None
        return sum(costs, Decimal("0"))  # type: ignore[arg-type]


@dataclass(frozen=True)
class OrderProfitability:
    fulfillment_groups: tuple[FulfillmentGroup, ...]
    courier_fee_per_shipment: Decimal
    total_revenue: Decimal
    total_cost: Decimal | None
    total_courier_fees: Decimal
    net_profit: Decimal | None  # None whenever total_cost is None -- insufficient data, not zero

    @property
    def fulfillment_group_count(self) -> int:
        return len(self.fulfillment_groups)


def group_line_items_by_vendor(line_items: list[LineItem]) -> list[FulfillmentGroup]:
    """
    Preserves first-seen vendor order (not sorted) so the group list is
    stable and predictable for a given input, which matters for
    reproducible profitability reports.
    """
    groups: dict[str, list[LineItem]] = {}
    for item in line_items:
        groups.setdefault(item.vendor, []).append(item)
    return [FulfillmentGroup(vendor=vendor, line_items=tuple(items)) for vendor, items in groups.items()]


def calculate_order_profitability(
    line_items: list[LineItem],
    *,
    courier_fee_per_shipment: Decimal,
) -> OrderProfitability:
    """
    Day 15: `recalculate profitability across courier fees` -- the courier
    fee is charged once per fulfillment group (one parcel per vendor),
    not once per order. An order split across 3 vendors pays 3x the
    per-shipment courier fee that a single-vendor order would.
    """
    groups = group_line_items_by_vendor(line_items)

    total_revenue = sum((group.revenue for group in groups), Decimal("0"))
    group_costs = [group.cost for group in groups]
    total_cost = None if any(c is None for c in group_costs) else sum(group_costs, Decimal("0"))  # type: ignore[arg-type]
    total_courier_fees = courier_fee_per_shipment * len(groups)

    net_profit = None if total_cost is None else total_revenue - total_cost - total_courier_fees

    return OrderProfitability(
        fulfillment_groups=tuple(groups),
        courier_fee_per_shipment=courier_fee_per_shipment,
        total_revenue=total_revenue,
        total_cost=total_cost,
        total_courier_fees=total_courier_fees,
        net_profit=net_profit,
    )
