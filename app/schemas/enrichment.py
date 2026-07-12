"""
Day 8: strict Pydantic schemas for the AI provider's structured product-enrichment
output. These are passed as the tool-use / structured-output schema to
the AI provider SDK — a malformed or half-generated response should fail
validation loudly rather than publish garbage to the storefront.

Day 8 [HIGH] add-on: `requires_full_review` flags the regulated
categories (health, beauty, electronics) that need 100% human review
before Draft -> Active, rather than the sampled review applied to
everything else.
"""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, field_validator


class MarketLocale(str, Enum):
    PAKISTAN_DOMESTIC = "pakistan_domestic"
    INTERNATIONAL = "international"


class ProductCategory(str, Enum):
    HEALTH = "health"
    BEAUTY = "beauty"
    ELECTRONICS = "electronics"
    HOME = "home"
    FASHION = "fashion"
    ACCESSORIES = "accessories"
    TOYS = "toys"
    OTHER = "other"


REGULATED_CATEGORIES: frozenset[ProductCategory] = frozenset(
    {ProductCategory.HEALTH, ProductCategory.BEAUTY, ProductCategory.ELECTRONICS}
)


def requires_full_review(category: ProductCategory) -> bool:
    """
    Day 8 [HIGH]: regulated categories get 100% human review before
    Draft -> Active; everything else goes through the sampled queue.
    """
    return category in REGULATED_CATEGORIES


class FaqItem(BaseModel):
    """Module 4 (AI creative -- content extension): one Q&A pair for a product's FAQ section."""

    model_config = {"extra": "forbid"}

    question: str = Field(min_length=5, max_length=200)
    answer: str = Field(min_length=5, max_length=1000)


class EnrichedListing(BaseModel):
    model_config = {"extra": "forbid"}

    source_product_id: str = Field(min_length=1)
    market: MarketLocale
    category: ProductCategory

    title: str = Field(min_length=10, max_length=255)
    bullet_points: list[str] = Field(min_length=3, max_length=6)
    seo_search_terms: list[str] = Field(min_length=3, max_length=15)

    # Module 4 (AI creative -- content extension): SEO meta fields and
    # per-image alt text pushed straight to Shopify's own SEO/image
    # fields (no image processing/storage needed -- these attach to the
    # existing raw_image_urls), plus a short FAQ section appended to the
    # product page body. Required (not optional/defaulted) for the same
    # reason title/bullet_points/seo_search_terms already are: a
    # regulated-category listing must not reach the storefront with
    # the AI provider having silently skipped a field the review gate expects to
    # see.
    meta_title: str = Field(min_length=10, max_length=70)
    meta_description: str = Field(min_length=50, max_length=160)
    image_alt_texts: list[str] = Field(min_length=1, max_length=10)
    faqs: list[FaqItem] = Field(min_length=2, max_length=6)

    @field_validator("title")
    @classmethod
    def title_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("title cannot be blank/whitespace")
        return stripped

    @field_validator("bullet_points")
    @classmethod
    def bullets_must_be_non_empty_and_unique(cls, value: list[str]) -> list[str]:
        cleaned = [b.strip() for b in value]
        if any(not b for b in cleaned):
            raise ValueError("bullet points cannot be blank")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("bullet points must be unique")
        return cleaned

    @field_validator("seo_search_terms")
    @classmethod
    def seo_terms_must_be_non_empty(cls, value: list[str]) -> list[str]:
        cleaned = [t.strip().lower() for t in value]
        if any(not t for t in cleaned):
            raise ValueError("seo search terms cannot be blank")
        return cleaned

    @field_validator("meta_title", "meta_description")
    @classmethod
    def meta_fields_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("meta_title/meta_description cannot be blank/whitespace")
        return stripped

    @field_validator("image_alt_texts")
    @classmethod
    def alt_texts_must_be_non_empty(cls, value: list[str]) -> list[str]:
        cleaned = [t.strip() for t in value]
        if any(not t for t in cleaned):
            raise ValueError("image alt texts cannot be blank")
        return cleaned

    @property
    def requires_full_review(self) -> bool:
        return requires_full_review(self.category)

    @property
    def expected_language(self) -> str:
        """
        Day 8 localization rule: Roman Urdu/English mix for Pakistani
        suppliers, clean English for Western markets. This is documentation
        of the rule for callers building the AI prompt, not enforced
        here — language quality isn't schema-validatable.
        """
        return "roman_urdu_english_mix" if self.market == MarketLocale.PAKISTAN_DOMESTIC else "clean_english"
