from datetime import datetime, timedelta

import pytest

from app.services.fraud import (
    OrderFingerprint,
    RiskTag,
    check_rto_blacklist,
    find_duplicate_order,
    levenshtein_distance,
    normalize_pakistani_phone,
    similarity_ratio,
)


class TestLevenshtein:
    def test_identical_strings(self):
        assert levenshtein_distance("house 12 street 5", "house 12 street 5") == 0

    def test_empty_strings(self):
        assert levenshtein_distance("", "") == 0
        assert levenshtein_distance("abc", "") == 3
        assert levenshtein_distance("", "abc") == 3

    def test_single_substitution(self):
        assert levenshtein_distance("cat", "bat") == 1

    def test_similarity_ratio_near_duplicate_address(self):
        a = "House 12, Street 5, DHA Phase 2, Lahore"
        b = "House 12 Street 5 DHA Phase 2 Lahore"  # same, punctuation dropped
        assert similarity_ratio(a, b) > 0.85

    def test_similarity_ratio_different_addresses(self):
        a = "House 12, Street 5, DHA Phase 2, Lahore"
        b = "Flat 400, Gulshan Block 9, Karachi"
        assert similarity_ratio(a, b) < 0.5


class TestPhoneNormalization:
    @pytest.mark.parametrize(
        "raw",
        ["03001234567", "+923001234567", "923001234567", "0092-300-1234567", "+92 300 123 4567"],
    )
    def test_all_variants_normalize_the_same(self, raw):
        assert normalize_pakistani_phone(raw) == "+923001234567"


class TestDuplicateDetection:
    def _order(self, order_id, phone, address, minutes_ago):
        return OrderFingerprint(
            order_id=order_id,
            customer_phone=phone,
            address_line=address,
            created_at=datetime(2026, 1, 1, 12, 0, 0) - timedelta(minutes=minutes_ago),
        )

    def test_same_phone_within_window_is_duplicate(self):
        candidate = self._order("new", "03001234567", "totally different address text", 0)
        recent = [self._order("old", "03001234567", "unrelated address string", 5)]
        assert find_duplicate_order(candidate, recent) is not None

    def test_similar_address_within_window_is_duplicate(self):
        candidate = self._order("new", "03119998888", "House 12 Street 5 DHA Lahore", 0)
        recent = [self._order("old", "03005556666", "House 12, Street 5, DHA, Lahore", 3)]
        assert find_duplicate_order(candidate, recent) is not None

    def test_outside_window_is_not_duplicate(self):
        candidate = self._order("new", "03001234567", "same address", 0)
        recent = [self._order("old", "03001234567", "same address", 11)]
        assert find_duplicate_order(candidate, recent) is None

    def test_different_phone_and_address_is_not_duplicate(self):
        candidate = self._order("new", "03001234567", "House 1 Street A", 0)
        recent = [self._order("old", "03219998888", "House 99 Street Z, different city", 2)]
        assert find_duplicate_order(candidate, recent) is None

    def test_ignores_itself(self):
        candidate = self._order("same-id", "03001234567", "addr", 0)
        recent = [self._order("same-id", "03001234567", "addr", 0)]
        assert find_duplicate_order(candidate, recent) is None


class TestBlacklist:
    def test_blacklisted_phone_flagged_high_risk(self):
        blacklist = {"03001234567"}
        assert check_rto_blacklist("+92 300 123 4567", blacklist) == RiskTag.HIGH_RISK_HOLD

    def test_clean_phone_passes(self):
        blacklist = {"03001234567"}
        assert check_rto_blacklist("03219998888", blacklist) == RiskTag.CLEAR

    def test_empty_blacklist_always_clear(self):
        assert check_rto_blacklist("03001234567", set()) == RiskTag.CLEAR
