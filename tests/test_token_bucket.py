"""Unit tests for the pure-logic token bucket in app/services/token_bucket.py."""
from __future__ import annotations

import pytest

from app.services.token_bucket import TokenBucketState, refill_and_consume


def test_first_call_with_no_prior_state_starts_full_and_allows():
    state, allowed = refill_and_consume(None, capacity=5, refill_per_second=1.0, now=1000.0)
    assert allowed is True
    assert state.tokens == 4.0
    assert state.last_refill_at == 1000.0


def test_exhausting_the_bucket_denies_further_requests():
    state, allowed = refill_and_consume(None, capacity=2, refill_per_second=0.0, now=0.0)
    assert allowed is True
    state, allowed = refill_and_consume(state, capacity=2, refill_per_second=0.0, now=0.1)
    assert allowed is True
    state, allowed = refill_and_consume(state, capacity=2, refill_per_second=0.0, now=0.2)
    assert allowed is False
    assert state.tokens == 0.0


def test_refill_over_elapsed_time_allows_a_later_request():
    state, allowed = refill_and_consume(None, capacity=1, refill_per_second=0.0, now=0.0)
    assert allowed is True
    state, allowed = refill_and_consume(state, capacity=1, refill_per_second=1.0, now=0.5)
    assert allowed is False

    state, allowed = refill_and_consume(state, capacity=1, refill_per_second=1.0, now=1.5)
    assert allowed is True


def test_refill_is_capped_at_capacity_not_unbounded():
    state, _ = refill_and_consume(None, capacity=3, refill_per_second=1.0, now=0.0)
    # A huge elapsed gap shouldn't let tokens exceed capacity.
    state, allowed = refill_and_consume(state, capacity=3, refill_per_second=1.0, now=10_000.0)
    assert allowed is True
    assert state.tokens == 2.0  # capped at 3, minus the 1 just consumed


def test_negative_elapsed_time_does_not_grant_tokens():
    # Clock skew / retried task with a stale `now` shouldn't refill backwards.
    state, _ = refill_and_consume(None, capacity=2, refill_per_second=1.0, now=100.0)
    state, allowed = refill_and_consume(state, capacity=2, refill_per_second=1.0, now=50.0)
    assert allowed is True  # 1 token was left from the first call
    assert state.tokens == 0.0


def test_requesting_more_tokens_than_capacity_is_never_allowed():
    state, allowed = refill_and_consume(None, capacity=1, refill_per_second=1.0, now=0.0, tokens_requested=2.0)
    assert allowed is False


@pytest.mark.parametrize("bad_capacity", [0, -1])
def test_non_positive_capacity_raises(bad_capacity):
    with pytest.raises(ValueError):
        refill_and_consume(None, capacity=bad_capacity, refill_per_second=1.0, now=0.0)


def test_negative_refill_rate_raises():
    with pytest.raises(ValueError):
        refill_and_consume(None, capacity=1, refill_per_second=-1.0, now=0.0)


def test_non_positive_tokens_requested_raises():
    with pytest.raises(ValueError):
        refill_and_consume(None, capacity=1, refill_per_second=1.0, now=0.0, tokens_requested=0)
