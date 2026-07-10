"""
Day 18: Keyword Blacklist Interceptor for ad copy.

Distinct from Day 9's trademark filter (app/services/quality_filters.py) --
that one guards IP/legal risk on the storefront listing itself; this one
guards ad-account-suspension risk on Meta/TikTok, which have their own
restricted-terms policies for ad *creative* (health claims, engagement
bait, personal-attribute call-outs) independent of trademark concerns.
Both share the same word-boundary-safe matcher (app/services/keyword_matching.py)
so neither repeats the substring-containment bug that briefly existed in
the trademark filter.

Pure logic, no I/O -- same rationale as every other services/ module here.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.services.keyword_matching import find_matching_keyword

# Not exhaustive -- a starting set of phrases that reliably trigger Meta/
# TikTok ad rejection or account-level review: unsubstantiated health/
# efficacy claims, engagement bait, and direct personal-attribute
# call-outs (Meta explicitly restricts ads that imply knowledge of a
# viewer's personal characteristics, e.g. "are you balding"). Extend via
# the AD_COPY_RESTRICTED_KEYWORDS env var in production, same convention
# as DEFAULT_TRADEMARKED_KEYWORDS.
DEFAULT_RESTRICTED_AD_KEYWORDS: frozenset[str] = frozenset(
    {
        "cure",
        "cures",
        "miracle cure",
        "guaranteed results",
        "100% guaranteed",
        "instant results",
        "lose weight fast",
        "melt fat",
        "melt away fat",
        "doctors hate this",
        "you won't believe",
        "click here",
        "fda approved",
        "clinically proven",
        "are you fat",
        "are you balding",
        "are you depressed",
    }
)


@dataclass(frozen=True)
class AdComplianceResult:
    matched_keyword: str | None = None

    @property
    def passed(self) -> bool:
        return self.matched_keyword is None


def check_ad_copy_compliance(
    *,
    headline: str,
    body: str,
    restricted_keywords: frozenset[str] = DEFAULT_RESTRICTED_AD_KEYWORDS,
) -> AdComplianceResult:
    """Day 18: checked before ad copy is considered ready for Day 19's campaign-creation flow to consume."""
    combined_text = f"{headline} {body}"
    matched = find_matching_keyword(combined_text, restricted_keywords)
    return AdComplianceResult(matched_keyword=matched)
