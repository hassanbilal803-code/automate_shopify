from decimal import Decimal

import pytest

from app.services.pricing import (
    calculate_domestic_price,
    calculate_international_price,
    round_to_nearest_pkr_increment,
)


class TestInternationalPrice:
    def test_basic_formula(self):
        # M_int = (10 * 3.0) + 4.99 = 34.99
        assert calculate_international_price(Decimal("10")) == Decimal("34.99")

    def test_zero_cost_still_charges_flat_fee(self):
        assert calculate_international_price(Decimal("0")) == Decimal("4.99")

    def test_custom_multiplier_and_fee(self):
        result = calculate_international_price(
            Decimal("20"), cost_multiplier=Decimal("2.5"), flat_fee=Decimal("2.00")
        )
        assert result == Decimal("52.00")

    def test_negative_cost_rejected(self):
        with pytest.raises(ValueError):
            calculate_international_price(Decimal("-1"))

    def test_result_has_two_decimal_places(self):
        result = calculate_international_price(Decimal("3.333"))
        assert result == result.quantize(Decimal("0.01"))


class TestRounding:
    @pytest.mark.parametrize(
        "value,expected",
        [
            (Decimal("1000"), Decimal("1000")),
            (Decimal("1024"), Decimal("1000")),
            (Decimal("1025"), Decimal("1050")),  # half rounds up
            (Decimal("1049"), Decimal("1050")),
            (Decimal("1074"), Decimal("1050")),
            (Decimal("0"), Decimal("0")),
        ],
    )
    def test_round_to_nearest_50(self, value, expected):
        assert round_to_nearest_pkr_increment(value) == expected

    def test_custom_increment(self):
        assert round_to_nearest_pkr_increment(Decimal("107"), Decimal("10")) == Decimal("110")

    def test_zero_increment_rejected(self):
        with pytest.raises(ValueError):
            round_to_nearest_pkr_increment(Decimal("100"), Decimal("0"))


class TestDomesticPrice:
    def test_basic_formula(self):
        # (500 * 2.2) + 150 + 250 = 1500 -> already on a 50 boundary
        result = calculate_domestic_price(Decimal("500"), Decimal("150"))
        assert result == Decimal("1500")

    def test_rounds_to_nearest_50(self):
        # (333 * 2.2) + 100 + 250 = 1082.6 -> rounds to 1100
        result = calculate_domestic_price(Decimal("333"), Decimal("100"))
        assert result == Decimal("1100")

    def test_negative_inputs_rejected(self):
        with pytest.raises(ValueError):
            calculate_domestic_price(Decimal("-1"), Decimal("100"))
        with pytest.raises(ValueError):
            calculate_domestic_price(Decimal("100"), Decimal("-1"))

    def test_zero_cost_still_includes_courier_and_rto_buffer(self):
        # (0 * 2.2) + 100 + 250 = 350
        result = calculate_domestic_price(Decimal("0"), Decimal("100"))
        assert result == Decimal("350")
