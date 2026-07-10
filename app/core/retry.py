"""
Shared exponential-backoff-with-jitter retry helper for outbound HTTP calls
to external APIs (Shopify Admin GraphQL today; any future courier/ad-network
client can reuse it). Hand-rolled rather than a dependency (tenacity, etc.)
for the same reason as the Levenshtein implementation in services/fraud.py:
this is a small, fully-specified algorithm, and adding a dependency for it
would be a net increase in surface area, not a reduction.
"""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")

logger = logging.getLogger("core.retry")


class RetryableError(Exception):
    """Raised by a callable passed to `retry_with_backoff` to signal a transient, retryable failure."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


async def retry_with_backoff(
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 5,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 30.0,
    operation_name: str = "operation",
) -> T:
    """
    Retries `operation` up to `max_attempts` times on `RetryableError`.
    Non-retryable exceptions propagate immediately -- callers are expected
    to raise `RetryableError` only for failures worth retrying (429, 5xx,
    connection errors), never for 4xx client errors that will just fail
    identically on every attempt.
    """
    last_error: RetryableError | None = None

    for attempt in range(max_attempts):
        try:
            return await operation()
        except RetryableError as exc:
            last_error = exc
            if attempt == max_attempts - 1:
                break

            if exc.retry_after_seconds is not None:
                delay = exc.retry_after_seconds
            else:
                delay = min(base_delay_seconds * (2**attempt) + random.uniform(0, 1), max_delay_seconds)

            logger.warning(
                "%s failed (attempt %d/%d), retrying in %.1fs: %s",
                operation_name,
                attempt + 1,
                max_attempts,
                delay,
                exc,
            )
            await asyncio.sleep(delay)

    assert last_error is not None
    raise last_error
