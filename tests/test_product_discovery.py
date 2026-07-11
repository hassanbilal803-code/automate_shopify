"""Tests app.services.product_discovery's pure scoring/rejection logic (no I/O)."""
from __future__ import annotations

from decimal import Decimal

from app.integrations.trend_providers import DiscoveredProductCandidate
from app.services.product_discovery import (
    ScoredCandidate,
    is_rejected,
    rank_and_cap,
    score_candidate,
    select_cheapest_across_providers,
)


def _candidate(**overrides) -> DiscoveredProductCandidate:
    defaults = dict(
        source_product_id="cj123",
        title="Wireless Charging Pad",
        description="A fast wireless charger",
        raw_cost=Decimal("5.00"),
        currency="USD",
        image_urls=["https://cdn.example.com/a.jpg"],
        category_hint=None,
        supplier_rating=None,
        shipping_days=None,
        review_count=None,
        review_avg_rating=None,
        estimated_monthly_sales=None,
        competition_score=None,
    )
    defaults.update(overrides)
    return DiscoveredProductCandidate(**defaults)


class TestScoreCandidate:
    def test_only_profit_margin_component_present_still_scores(self):
        # raw_cost > 0 always contributes the profit-margin component --
        # every other field defaults to None in the fixture.
        score = score_candidate(_candidate())
        assert Decimal("0") < score <= Decimal("100")

    def test_zero_cost_candidate_with_nothing_else_scores_zero(self):
        assert score_candidate(_candidate(raw_cost=Decimal("0"))) == Decimal("0")

    def test_high_supplier_rating_increases_score(self):
        low = score_candidate(_candidate(supplier_rating=Decimal("1.0")))
        high = score_candidate(_candidate(supplier_rating=Decimal("5.0")))
        assert high > low

    def test_fast_shipping_increases_score(self):
        slow = score_candidate(_candidate(shipping_days=40))
        fast = score_candidate(_candidate(shipping_days=3))
        assert fast > slow

    def test_shipping_beyond_ceiling_floors_at_zero_contribution(self):
        # 3 - 30 is the documented linear range; anything past 30 must not go negative.
        very_slow = score_candidate(_candidate(shipping_days=90))
        floor = score_candidate(_candidate(shipping_days=30))
        assert very_slow == floor

    def test_low_review_count_dampens_high_rating(self):
        few_reviews = score_candidate(_candidate(review_avg_rating=Decimal("5.0"), review_count=2))
        many_reviews = score_candidate(_candidate(review_avg_rating=Decimal("5.0"), review_count=500))
        assert many_reviews > few_reviews

    def test_lower_competition_score_increases_score(self):
        high_competition = score_candidate(_candidate(competition_score=Decimal("0.9")))
        low_competition = score_candidate(_candidate(competition_score=Decimal("0.1")))
        assert low_competition > high_competition

    def test_cheaper_item_scores_higher_profit_margin_component(self):
        """Under the fixed cost_multiplier + flat_fee formula, a cheaper item has a structurally higher margin %."""
        cheap = score_candidate(_candidate(raw_cost=Decimal("1.00")))
        expensive = score_candidate(_candidate(raw_cost=Decimal("500.00")))
        assert cheap > expensive

    def test_missing_fields_are_excluded_not_defaulted(self):
        """A candidate with only cost data must not be penalized as if missing fields were the worst possible value."""
        sparse = score_candidate(_candidate())
        # Adding a genuinely bad supplier rating should only ever pull the score down, never up --
        # confirms missing != best-case, and explicitly-bad != ignored.
        with_bad_rating = score_candidate(_candidate(supplier_rating=Decimal("0.5")))
        assert with_bad_rating < sparse


class TestIsRejected:
    def test_clean_candidate_is_not_rejected(self):
        assert is_rejected(_candidate()) is None

    def test_restricted_keyword_in_title_is_rejected(self):
        reason = is_rejected(_candidate(title="Replica Designer Watch"))
        assert reason is not None
        assert "replica" in reason

    def test_restricted_keyword_in_description_is_rejected(self):
        reason = is_rejected(_candidate(description="This is a counterfeit product"))
        assert reason is not None
        assert "counterfeit" in reason

    def test_keyword_match_is_word_boundary_safe(self):
        """'fake' must not match inside an unrelated word like 'firefake' -- word-boundary safe, same as quality_filters."""
        assert is_rejected(_candidate(title="Firefakestone Tires")) is None

    def test_low_supplier_rating_is_rejected(self):
        reason = is_rejected(_candidate(supplier_rating=Decimal("2.0")))
        assert reason is not None
        assert "supplier rating" in reason

    def test_supplier_rating_at_threshold_is_not_rejected(self):
        assert is_rejected(_candidate(supplier_rating=Decimal("3.0"))) is None

    def test_shipping_time_over_ceiling_is_rejected(self):
        reason = is_rejected(_candidate(shipping_days=60))
        assert reason is not None
        assert "shipping time" in reason

    def test_shipping_time_at_ceiling_is_not_rejected(self):
        assert is_rejected(_candidate(shipping_days=45)) is None

    def test_custom_thresholds_are_respected(self):
        assert is_rejected(_candidate(supplier_rating=Decimal("3.5")), min_supplier_rating=Decimal("4.0")) is not None


class TestSelectCheapestAcrossProviders:
    def test_same_titled_candidate_from_two_providers_keeps_cheapest(self):
        scored = [
            ScoredCandidate(
                provider_name="cjdropshipping",
                candidate=_candidate(source_product_id="cj1", title="Wireless Charging Pad", raw_cost=Decimal("8.00")),
                score=Decimal("70"),
            ),
            ScoredCandidate(
                provider_name="aliexpress",
                candidate=_candidate(source_product_id="ali1", title="wireless charging pad", raw_cost=Decimal("5.00")),
                score=Decimal("65"),
            ),
        ]

        result = select_cheapest_across_providers(scored)

        assert len(result) == 1
        assert result[0].provider_name == "aliexpress"
        assert result[0].candidate.raw_cost == Decimal("5.00")

    def test_distinctly_titled_candidates_all_kept(self):
        scored = [
            ScoredCandidate(provider_name="cjdropshipping", candidate=_candidate(title="Wireless Charging Pad"), score=Decimal("70")),
            ScoredCandidate(provider_name="aliexpress", candidate=_candidate(title="LED Strip Lights"), score=Decimal("65")),
        ]

        assert len(select_cheapest_across_providers(scored)) == 2

    def test_equal_price_keeps_first_seen(self):
        first = ScoredCandidate(
            provider_name="cjdropshipping",
            candidate=_candidate(source_product_id="cj1", title="Same Product", raw_cost=Decimal("5.00")),
            score=Decimal("70"),
        )
        second = ScoredCandidate(
            provider_name="aliexpress",
            candidate=_candidate(source_product_id="ali1", title="Same Product", raw_cost=Decimal("5.00")),
            score=Decimal("65"),
        )

        result = select_cheapest_across_providers([first, second])

        assert len(result) == 1
        assert result[0].provider_name == "cjdropshipping"


class TestRankAndCap:
    def test_keeps_only_top_n_by_score(self):
        scored = [
            ScoredCandidate(provider_name="p", candidate=_candidate(source_product_id=str(i), title=f"Product {i}"), score=Decimal(i))
            for i in range(5)
        ]

        result = rank_and_cap(scored, max_count=2)

        assert [item.score for item in result] == [Decimal("4"), Decimal("3")]

    def test_fewer_candidates_than_cap_returns_all(self):
        scored = [ScoredCandidate(provider_name="p", candidate=_candidate(), score=Decimal("50"))]

        assert len(rank_and_cap(scored, max_count=20)) == 1
