"""
Module 1 (autonomous product discovery): pure scoring/rejection logic
over a DiscoveredProductCandidate, run before anything is spent enriching
it -- same "no I/O" rationale as pricing.py/quality_filters.py/fraud.py.

Deliberately does NOT score "product quality", "sales trend", or
"seasonality" from the original spec: no discovery-time data source in
this phase reports them. Quality is properly assessed by Day 8
enrichment plus the existing human-review gates, not guessed at from a
raw supplier listing; trend/seasonality would need historical
time-series data none of the providers in app.integrations.trend_providers
return. Inventing fake numbers for them would be worse than leaving them
out -- same "never fabricate a number you don't have" principle as
app.services.split_shipment's indeterminate-profit handling.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.integrations.trend_providers import DiscoveredProductCandidate
from app.services.keyword_matching import find_matching_keyword
from app.services.pricing import calculate_international_price

# Not exhaustive -- a starting set of terms that should stop a candidate
# before it's ever enriched. Extend via the PRODUCT_DISCOVERY_REJECTED_KEYWORDS
# env var in production rather than editing this list, same convention as
# quality_filters.DEFAULT_TRADEMARKED_KEYWORDS.
DEFAULT_REJECTED_PRODUCT_KEYWORDS: frozenset[str] = frozenset(
    {
        "replica",
        "counterfeit",
        "knockoff",
        "bootleg",
        "weapon",
        "firearm",
        "ammunition",
        "explosive",
        "prescription",
        "controlled substance",
    }
)


@dataclass(frozen=True)
class ScoringWeights:
    """
    Relative weights, not required to sum to any particular total --
    `score_candidate` normalizes over only the components a given
    candidate actually has data for, so these just express *relative*
    importance between components that are present.
    """

    popularity: Decimal = Decimal("20")
    supplier_rating: Decimal = Decimal("15")
    shipping_speed: Decimal = Decimal("10")
    reviews: Decimal = Decimal("20")
    profit_margin: Decimal = Decimal("20")
    competition: Decimal = Decimal("15")


def score_candidate(candidate: DiscoveredProductCandidate, *, weights: ScoringWeights = ScoringWeights()) -> Decimal:
    """
    0-100 weighted score. A component a provider didn't report is
    excluded from both the numerator and the weight total entirely --
    never defaulted to 0 (a provider that simply doesn't report review
    counts must not be scored as if it had terrible reviews) and never
    defaulted to 100 either (the opposite fabrication).

    Profit margin is computed from the real Day 3 international pricing
    formula (`calculate_international_price`), not a separate guess:
    under that fixed cost_multiplier + flat_fee formula, margin % is
    structurally higher for cheaper items (the flat fee matters more
    relative to a small cost) and approaches cost_multiplier's floor for
    expensive ones -- a genuine, reusable signal already tested
    elsewhere in this codebase, not a new fabricated heuristic. This
    reuses the *international* formula as a default estimate regardless
    of the candidate's eventual market, since discovery doesn't assign a
    market -- the real, market-correct price is computed later by the
    existing Day 9 pipeline once the product is actually being priced
    for publish.
    """
    components: list[tuple[Decimal, Decimal]] = []

    if candidate.estimated_monthly_sales is not None:
        # 1000+ monthly sales maxes this component out; scales linearly below that.
        normalized = min(Decimal("100"), Decimal(candidate.estimated_monthly_sales) / Decimal("10"))
        components.append((weights.popularity, normalized))

    if candidate.supplier_rating is not None:
        components.append((weights.supplier_rating, (candidate.supplier_rating / Decimal("5")) * Decimal("100")))

    if candidate.shipping_days is not None:
        # 3 days or fewer scores 100; 30+ days scores 0; linear between.
        normalized = max(
            Decimal("0"),
            Decimal("100") - (Decimal(candidate.shipping_days) - Decimal("3")) * Decimal("100") / Decimal("27"),
        )
        components.append((weights.shipping_speed, normalized))

    if candidate.review_avg_rating is not None:
        review_score = (candidate.review_avg_rating / Decimal("5")) * Decimal("100")
        if candidate.review_count is not None:
            # Damp the score when the review count is small -- 4.9 stars
            # off 2 reviews is a much weaker signal than 4.9 off 2000.
            confidence = min(Decimal("1"), Decimal(candidate.review_count) / Decimal("100"))
            review_score = review_score * confidence
        components.append((weights.reviews, review_score))

    if candidate.raw_cost > 0:
        estimated_price = calculate_international_price(candidate.raw_cost)
        profit_margin_ratio = (estimated_price - candidate.raw_cost) / estimated_price
        components.append((weights.profit_margin, profit_margin_ratio * Decimal("100")))

    if candidate.competition_score is not None:
        components.append((weights.competition, (Decimal("1") - candidate.competition_score) * Decimal("100")))

    if not components:
        return Decimal("0")

    total_weight = sum(w for w, _ in components)
    weighted_sum = sum(w * s for w, s in components)
    return (weighted_sum / total_weight).quantize(Decimal("0.01"))


def _normalize_title_for_dedup(title: str) -> str:
    return " ".join(title.strip().lower().split())


@dataclass(frozen=True)
class ScoredCandidate:
    provider_name: str
    candidate: DiscoveredProductCandidate
    score: Decimal


def select_cheapest_across_providers(scored: list[ScoredCandidate]) -> list[ScoredCandidate]:
    """
    The same physical product commonly turns up under more than one
    supplier in a single discovery run (e.g. the same gadget listed on
    both CJdropshipping and AliExpress) -- no provider shares a common
    cross-platform product ID to match on, so this matches on normalized
    (lowercased, whitespace-collapsed) title and keeps only the
    cheapest-sourced candidate per match. A real, working first pass
    (an exact normalized-title match is a genuine signal the two
    listings are the same item), not an exhaustive one -- fuzzy/semantic
    title matching or a real GTIN/barcode lookup would catch more
    duplicates but is a further-out capability, not something to fake
    here. Ties (identical price) keep whichever was seen first.
    """
    best_by_title: dict[str, ScoredCandidate] = {}
    for item in scored:
        key = _normalize_title_for_dedup(item.candidate.title)
        existing = best_by_title.get(key)
        if existing is None or item.candidate.raw_cost < existing.candidate.raw_cost:
            best_by_title[key] = item
    return list(best_by_title.values())


def rank_and_cap(scored: list[ScoredCandidate], *, max_count: int) -> list[ScoredCandidate]:
    """
    "These N products are worth selling": keeps only the top `max_count`
    candidates by score out of everything that already passed
    is_rejected/score_candidate's threshold in this run, instead of
    turning every single passing candidate into a live Product row.
    """
    return sorted(scored, key=lambda item: item.score, reverse=True)[:max_count]


def is_rejected(
    candidate: DiscoveredProductCandidate,
    *,
    rejected_keywords: frozenset[str] = DEFAULT_REJECTED_PRODUCT_KEYWORDS,
    min_supplier_rating: Decimal = Decimal("3.0"),
    max_shipping_days: int = 45,
) -> str | None:
    """
    First-pass automated rejection -- copyrighted/branded/prohibited/
    dangerous keyword match, an unacceptably low supplier rating, or an
    uneconomical shipping time. Returns the rejection reason, or `None`
    if the candidate should proceed. This is *not* a substitute for the
    existing Day 9 quality filter or Day 8 regulated-category review --
    those still run unchanged on anything that passes this gate; this
    only stops obviously-wrong candidates before a Claude enrichment
    call is ever spent on them.
    """
    combined_text = f"{candidate.title} {candidate.description or ''}"
    matched = find_matching_keyword(combined_text, rejected_keywords)
    if matched is not None:
        return f"restricted keyword: {matched!r}"

    if candidate.supplier_rating is not None and candidate.supplier_rating < min_supplier_rating:
        return f"supplier rating too low: {candidate.supplier_rating} < {min_supplier_rating}"

    if candidate.shipping_days is not None and candidate.shipping_days > max_shipping_days:
        return f"shipping time too long: {candidate.shipping_days} days > {max_shipping_days}"

    return None
