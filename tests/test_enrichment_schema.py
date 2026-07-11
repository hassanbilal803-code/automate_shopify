import pytest
from pydantic import ValidationError

from app.schemas.enrichment import (
    EnrichedListing,
    MarketLocale,
    ProductCategory,
    requires_full_review,
)


def _valid_payload(**overrides):
    payload = dict(
        source_product_id="prod_123",
        market=MarketLocale.PAKISTAN_DOMESTIC,
        category=ProductCategory.HOME,
        title="Premium Non-Stick Cooking Pan Set",
        bullet_points=["Even heat distribution", "Dishwasher safe", "Durable non-stick coating"],
        seo_search_terms=["cooking pan", "non stick pan", "kitchen set"],
        meta_title="Premium Non-Stick Cooking Pan Set",
        meta_description="Even heat distribution, dishwasher safe, durable non-stick coating for everyday cooking.",
        image_alt_texts=["Non-stick cooking pan set on a stovetop"],
        faqs=[
            {"question": "Is this dishwasher safe?", "answer": "Yes, fully dishwasher safe."},
            {"question": "What sizes are included?", "answer": "A set of three pans in common sizes."},
        ],
    )
    payload.update(overrides)
    return payload


class TestEnrichedListingValidation:
    def test_valid_payload_parses(self):
        listing = EnrichedListing(**_valid_payload())
        assert listing.title == "Premium Non-Stick Cooking Pan Set"

    def test_blank_title_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(title="   "))

    def test_too_few_bullets_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(bullet_points=["Only one", "Two"]))

    def test_duplicate_bullets_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(bullet_points=["Same", "Same", "Different"]))

    def test_blank_bullet_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(bullet_points=["Good one", "  ", "Another good one"]))

    def test_extra_fields_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(unexpected_field="nope"))

    def test_invalid_category_rejected(self):
        with pytest.raises(ValidationError):
            EnrichedListing(**_valid_payload(category="not_a_real_category"))


class TestRegulatedCategoryReview:
    @pytest.mark.parametrize("category", [ProductCategory.HEALTH, ProductCategory.BEAUTY, ProductCategory.ELECTRONICS])
    def test_regulated_categories_require_full_review(self, category):
        listing = EnrichedListing(**_valid_payload(category=category))
        assert listing.requires_full_review is True
        assert requires_full_review(category) is True

    @pytest.mark.parametrize("category", [ProductCategory.HOME, ProductCategory.FASHION, ProductCategory.TOYS])
    def test_non_regulated_categories_do_not_require_full_review(self, category):
        listing = EnrichedListing(**_valid_payload(category=category))
        assert listing.requires_full_review is False


class TestExpectedLanguage:
    def test_pakistan_market_expects_roman_urdu_mix(self):
        listing = EnrichedListing(**_valid_payload(market=MarketLocale.PAKISTAN_DOMESTIC))
        assert listing.expected_language == "roman_urdu_english_mix"

    def test_international_market_expects_clean_english(self):
        listing = EnrichedListing(**_valid_payload(market=MarketLocale.INTERNATIONAL))
        assert listing.expected_language == "clean_english"
