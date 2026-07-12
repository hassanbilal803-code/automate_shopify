from decimal import Decimal

from app.services.guardrails import (
    ChargebackAlertLevel,
    evaluate_chargeback_ratio,
    find_overconcentrated_ad_accounts,
    is_courier_fee_plausible,
    is_rto_penalty_plausible,
    is_supplier_cost_change_plausible,
    should_halt_for_spend_cap,
    should_pause_ad_set_for_stockout,
    should_pause_for_roas,
)


class TestRoasFloor:
    def test_below_floor_pauses(self):
        assert should_pause_for_roas(Decimal("1.5")) is True

    def test_at_floor_does_not_pause(self):
        assert should_pause_for_roas(Decimal("2.0")) is False

    def test_above_floor_does_not_pause(self):
        assert should_pause_for_roas(Decimal("3.2")) is False

    def test_custom_floor(self):
        assert should_pause_for_roas(Decimal("2.5"), floor=Decimal("3.0")) is True


class TestSpendCap:
    def test_under_cap_does_not_halt(self):
        assert should_halt_for_spend_cap(Decimal("50"), daily_cap=Decimal("100")) is False

    def test_at_cap_halts(self):
        assert should_halt_for_spend_cap(Decimal("100"), daily_cap=Decimal("100")) is True

    def test_over_cap_halts(self):
        assert should_halt_for_spend_cap(Decimal("150"), daily_cap=Decimal("100")) is True

    def test_ai_spend_cap_same_semantics(self):
        # Day 8: same guardrail shape reused for the AI provider daily cap
        assert should_halt_for_spend_cap(Decimal("25.00"), daily_cap=Decimal("25.00")) is True
        assert should_halt_for_spend_cap(Decimal("24.99"), daily_cap=Decimal("25.00")) is False


class TestStockoutCircuitBreaker:
    def test_zero_stock_pauses(self):
        assert should_pause_ad_set_for_stockout(0) is True

    def test_negative_stock_pauses(self):
        assert should_pause_ad_set_for_stockout(-3) is True

    def test_positive_stock_does_not_pause(self):
        assert should_pause_ad_set_for_stockout(5) is False


class TestChargebackRatio:
    def test_below_amber_is_clear(self):
        assert evaluate_chargeback_ratio(Decimal("0.005")) == ChargebackAlertLevel.CLEAR

    def test_at_amber_threshold(self):
        assert evaluate_chargeback_ratio(Decimal("0.0075")) == ChargebackAlertLevel.AMBER

    def test_between_amber_and_hard_stop(self):
        assert evaluate_chargeback_ratio(Decimal("0.009")) == ChargebackAlertLevel.AMBER

    def test_at_hard_stop_threshold(self):
        assert evaluate_chargeback_ratio(Decimal("0.01")) == ChargebackAlertLevel.HARD_STOP

    def test_above_hard_stop(self):
        assert evaluate_chargeback_ratio(Decimal("0.02")) == ChargebackAlertLevel.HARD_STOP


class TestRtoPenaltyPlausibility:
    def test_typical_roadmap_range_is_plausible(self):
        assert is_rto_penalty_plausible(Decimal("150")) is True
        assert is_rto_penalty_plausible(Decimal("250")) is True

    def test_zero_is_plausible(self):
        assert is_rto_penalty_plausible(Decimal("0")) is True

    def test_negative_is_implausible(self):
        assert is_rto_penalty_plausible(Decimal("-50")) is False

    def test_at_ceiling_is_plausible(self):
        assert is_rto_penalty_plausible(Decimal("1000")) is True

    def test_above_ceiling_is_implausible(self):
        assert is_rto_penalty_plausible(Decimal("1000.01")) is False

    def test_order_of_magnitude_outlier_is_implausible(self):
        assert is_rto_penalty_plausible(Decimal("50000")) is False

    def test_custom_ceiling(self):
        assert is_rto_penalty_plausible(Decimal("300"), max_plausible=Decimal("250")) is False


class TestCourierFeePlausibility:
    def test_typical_placeholder_fee_is_plausible(self):
        assert is_courier_fee_plausible(Decimal("200")) is True

    def test_zero_is_plausible(self):
        assert is_courier_fee_plausible(Decimal("0")) is True

    def test_negative_is_implausible(self):
        assert is_courier_fee_plausible(Decimal("-10")) is False

    def test_at_ceiling_is_plausible(self):
        assert is_courier_fee_plausible(Decimal("1000")) is True

    def test_above_ceiling_is_implausible(self):
        assert is_courier_fee_plausible(Decimal("1000.01")) is False

    def test_order_of_magnitude_outlier_is_implausible(self):
        assert is_courier_fee_plausible(Decimal("75000")) is False


class TestSupplierCostChangePlausibility:
    def test_unchanged_cost_is_plausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("10.00")) is True

    def test_moderate_increase_is_plausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("15.00")) is True

    def test_moderate_decrease_is_plausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("7.00")) is True

    def test_at_ceiling_multiple_is_plausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("50.00")) is True

    def test_above_ceiling_multiple_is_implausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("50.01")) is False

    def test_far_below_inverse_ceiling_is_implausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("1.00")) is False

    def test_negative_new_cost_is_implausible(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("-5.00")) is False

    def test_zero_previous_cost_only_applies_absolute_floor(self):
        """No prior real cost to compare a *change* against (e.g. first sync) -- any non-negative new cost passes."""
        assert is_supplier_cost_change_plausible(Decimal("0"), Decimal("999.00")) is True

    def test_custom_max_multiple(self):
        assert is_supplier_cost_change_plausible(Decimal("10.00"), Decimal("25.00"), max_multiple=Decimal("2")) is False


class TestAdAccountDiversification:
    def test_no_account_over_threshold(self):
        spend = {"acct_a": Decimal("30"), "acct_b": Decimal("35"), "acct_c": Decimal("35")}
        assert find_overconcentrated_ad_accounts(spend) == []

    def test_single_account_over_threshold_flagged(self):
        spend = {"acct_a": Decimal("50"), "acct_b": Decimal("25"), "acct_c": Decimal("25")}
        assert find_overconcentrated_ad_accounts(spend) == ["acct_a"]

    def test_zero_total_spend_returns_empty(self):
        spend = {"acct_a": Decimal("0"), "acct_b": Decimal("0")}
        assert find_overconcentrated_ad_accounts(spend) == []

    def test_single_account_takes_everything(self):
        spend = {"acct_a": Decimal("100")}
        assert find_overconcentrated_ad_accounts(spend) == ["acct_a"]
