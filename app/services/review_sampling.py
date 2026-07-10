"""
Day 8 [HIGH]: human review queue sampling. Distinct from
`requires_full_review` (100% review for regulated categories,
already wired in app/tasks/product_pipeline.py) -- this is the *other*
half of Day 8's requirement: even outside those categories, some
fraction of AI-enriched listings should be spot-checked before going
live, to catch enrichment quality drift (a subtly-wrong title, a
misleading bullet point) that wouldn't otherwise surface until a real
customer complaint.

Pure logic, no I/O -- same rationale as every other services/ module
here. `random_value` is injected rather than this module calling
`random.random()` itself, so the decision stays deterministically
testable; the caller (app.tasks.product_pipeline) supplies the real
random draw.
"""
from __future__ import annotations


def should_sample_for_review(*, random_value: float, sample_rate: float) -> bool:
    if not 0.0 <= sample_rate <= 1.0:
        raise ValueError("sample_rate must be between 0.0 and 1.0")
    if not 0.0 <= random_value <= 1.0:
        raise ValueError("random_value must be between 0.0 and 1.0")
    return random_value < sample_rate
