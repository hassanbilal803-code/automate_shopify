"""
Day 9: automated quality filters that auto-delete listings before they ever
reach Draft -> Active. Two independent checks, both pure functions -- no I/O
-- so they're testable without a DB or the Shopify API, matching the pattern
in pricing.py/fraud.py/guardrails.py.

A listing failing either check is deleted rather than published-with-a-flag:
a missing image means the listing can't be legally sold in most markets
(no photo of the actual item), and a trademarked keyword is a direct IP/ad-
account-suspension risk (Day 18's ad copy filter guards the same risk on
the marketing side) -- both are "must not ship", not "ship with caveats".
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.services.keyword_matching import find_matching_keyword

# Not exhaustive -- a starting set of commonly-flagged brand/trademark terms
# that show up in dropshipped listing titles/bullets. Extend via the
# QUALITY_TRADEMARKED_KEYWORDS env var in production rather than editing
# this list, so a new term can be blocked without a deploy.
DEFAULT_TRADEMARKED_KEYWORDS: frozenset[str] = frozenset(
    {
        "nike",
        "adidas",
        "apple",
        "iphone",
        "samsung",
        "disney",
        "marvel",
        "gucci",
        "rolex",
        "louis vuitton",
        "chanel",
        "supreme",
        "playstation",
        "xbox",
    }
)


class QualityIssue(str, Enum):
    MISSING_IMAGES = "missing_images"
    TRADEMARKED_KEYWORD = "trademarked_keyword"


@dataclass(frozen=True)
class QualityCheckResult:
    issues: tuple[QualityIssue, ...]
    matched_keyword: str | None = None

    @property
    def passed(self) -> bool:
        return not self.issues


def check_listing_quality(
    *,
    image_urls: list[str],
    title: str,
    bullet_points: list[str],
    trademarked_keywords: frozenset[str] = DEFAULT_TRADEMARKED_KEYWORDS,
) -> QualityCheckResult:
    """
    Day 9: `Auto-delete listings missing images or trademarked keywords`.
    Runs after AI enrichment (Day 8) produces title/bullets, and before
    pricing/publish -- a listing that fails this never gets a price or
    reaches the Shopify API.
    """
    issues: list[QualityIssue] = []
    matched_keyword: str | None = None

    if not image_urls or all(not url.strip() for url in image_urls):
        issues.append(QualityIssue.MISSING_IMAGES)

    searchable_text = " ".join([title, *bullet_points])
    matched_keyword = find_matching_keyword(searchable_text, trademarked_keywords)
    if matched_keyword is not None:
        issues.append(QualityIssue.TRADEMARKED_KEYWORD)

    return QualityCheckResult(issues=tuple(issues), matched_keyword=matched_keyword)
