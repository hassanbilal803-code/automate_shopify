from decimal import Decimal

from app.services.split_shipment import (
    LineItem,
    calculate_order_profitability,
    group_line_items_by_vendor,
)


def _item(vendor, quantity=1, unit_price="10.00", unit_cost="5.00", source_product_id="p1"):
    return LineItem(
        source_product_id=source_product_id,
        vendor=vendor,
        quantity=quantity,
        unit_price=Decimal(unit_price),
        unit_cost=None if unit_cost is None else Decimal(unit_cost),
    )


class TestLineItem:
    def test_revenue_and_cost_computed_from_quantity(self):
        item = _item("VendorA", quantity=3, unit_price="10.00", unit_cost="4.00")
        assert item.revenue == Decimal("30.00")
        assert item.cost == Decimal("12.00")

    def test_cost_is_none_when_unit_cost_unknown(self):
        item = _item("VendorA", unit_cost=None)
        assert item.cost is None


class TestGroupByVendor:
    def test_single_vendor_single_group(self):
        items = [_item("VendorA"), _item("VendorA", source_product_id="p2")]
        groups = group_line_items_by_vendor(items)
        assert len(groups) == 1
        assert groups[0].vendor == "VendorA"
        assert len(groups[0].line_items) == 2

    def test_multiple_vendors_multiple_groups(self):
        items = [_item("VendorA"), _item("VendorB"), _item("VendorA", source_product_id="p2")]
        groups = group_line_items_by_vendor(items)
        assert {g.vendor for g in groups} == {"VendorA", "VendorB"}
        vendor_a_group = next(g for g in groups if g.vendor == "VendorA")
        assert len(vendor_a_group.line_items) == 2

    def test_preserves_first_seen_order(self):
        items = [_item("VendorB"), _item("VendorA", source_product_id="p2")]
        groups = group_line_items_by_vendor(items)
        assert [g.vendor for g in groups] == ["VendorB", "VendorA"]

    def test_group_cost_none_if_any_item_cost_unknown(self):
        items = [_item("VendorA", unit_cost="5.00"), _item("VendorA", source_product_id="p2", unit_cost=None)]
        groups = group_line_items_by_vendor(items)
        assert groups[0].cost is None

    def test_group_revenue_always_computable(self):
        items = [_item("VendorA", unit_cost=None, unit_price="10.00")]
        groups = group_line_items_by_vendor(items)
        assert groups[0].revenue == Decimal("10.00")


class TestCalculateOrderProfitability:
    def test_single_vendor_pays_courier_fee_once(self):
        items = [_item("VendorA", quantity=2, unit_price="20.00", unit_cost="10.00")]
        result = calculate_order_profitability(items, courier_fee_per_shipment=Decimal("200"))
        assert result.fulfillment_group_count == 1
        assert result.total_revenue == Decimal("40.00")
        assert result.total_cost == Decimal("20.00")
        assert result.total_courier_fees == Decimal("200")
        assert result.net_profit == Decimal("40.00") - Decimal("20.00") - Decimal("200")

    def test_two_vendors_pay_courier_fee_twice(self):
        items = [
            _item("VendorA", quantity=1, unit_price="500.00", unit_cost="200.00"),
            _item("VendorB", quantity=1, unit_price="500.00", unit_cost="200.00", source_product_id="p2"),
        ]
        result = calculate_order_profitability(items, courier_fee_per_shipment=Decimal("200"))
        assert result.fulfillment_group_count == 2
        assert result.total_courier_fees == Decimal("400")  # 200 * 2 groups, not 200 flat
        assert result.total_revenue == Decimal("1000.00")
        assert result.total_cost == Decimal("400.00")
        assert result.net_profit == Decimal("200.00")  # 1000 - 400 - 400

    def test_splitting_can_turn_profit_into_loss(self):
        """The core Day 15 insight: same items, same total cost/revenue, but split across 3 vendors instead of 1."""
        single_vendor = [
            _item("VendorA", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p1"),
            _item("VendorA", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p2"),
            _item("VendorA", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p3"),
        ]
        three_vendors = [
            _item("VendorA", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p1"),
            _item("VendorB", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p2"),
            _item("VendorC", quantity=1, unit_price="100.00", unit_cost="60.00", source_product_id="p3"),
        ]
        courier_fee = Decimal("50")
        single_result = calculate_order_profitability(single_vendor, courier_fee_per_shipment=courier_fee)
        split_result = calculate_order_profitability(three_vendors, courier_fee_per_shipment=courier_fee)

        assert single_result.total_revenue == split_result.total_revenue
        assert single_result.total_cost == split_result.total_cost
        assert single_result.net_profit > split_result.net_profit
        assert single_result.net_profit - split_result.net_profit == courier_fee * 2  # 2 extra shipments

    def test_unknown_cost_makes_net_profit_none_not_zero(self):
        items = [_item("VendorA", unit_cost=None)]
        result = calculate_order_profitability(items, courier_fee_per_shipment=Decimal("200"))
        assert result.total_cost is None
        assert result.net_profit is None
        # Revenue and courier fee are still knowable even when cost isn't.
        assert result.total_revenue == Decimal("10.00")
        assert result.total_courier_fees == Decimal("200")

    def test_empty_line_items(self):
        result = calculate_order_profitability([], courier_fee_per_shipment=Decimal("200"))
        assert result.fulfillment_group_count == 0
        assert result.total_revenue == Decimal("0")
        assert result.total_cost == Decimal("0")
        assert result.total_courier_fees == Decimal("0")
        assert result.net_profit == Decimal("0")
