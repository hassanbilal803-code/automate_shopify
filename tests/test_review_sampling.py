"""Unit tests for the pure-logic Day 8 [HIGH] review-sampling decision."""
from __future__ import annotations

import pytest

from app.services.review_sampling import should_sample_for_review


def test_random_value_below_rate_is_sampled():
    assert should_sample_for_review(random_value=0.05, sample_rate=0.10) is True


def test_random_value_above_rate_is_not_sampled():
    assert should_sample_for_review(random_value=0.50, sample_rate=0.10) is False


def test_random_value_equal_to_rate_is_not_sampled():
    # Half-open interval [0, rate) -- consistent with random.random()'s own [0.0, 1.0) range.
    assert should_sample_for_review(random_value=0.10, sample_rate=0.10) is False


def test_zero_sample_rate_never_samples():
    assert should_sample_for_review(random_value=0.0, sample_rate=0.0) is False


def test_full_sample_rate_always_samples():
    assert should_sample_for_review(random_value=0.999, sample_rate=1.0) is True


@pytest.mark.parametrize("bad_rate", [-0.1, 1.1])
def test_invalid_sample_rate_raises(bad_rate):
    with pytest.raises(ValueError):
        should_sample_for_review(random_value=0.5, sample_rate=bad_rate)


@pytest.mark.parametrize("bad_value", [-0.1, 1.1])
def test_invalid_random_value_raises(bad_value):
    with pytest.raises(ValueError):
        should_sample_for_review(random_value=bad_value, sample_rate=0.5)
