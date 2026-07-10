"""
Day 18: Celery task generating ad copy for a newly-published product,
running it through the restricted-terms compliance filter
(app.services.ad_copy_filter), and automatically rewriting via Claude up
to a bounded number of attempts when a violation is caught. Enqueued from
app.tasks.product_pipeline right after a product is marked ACTIVE.

Same fresh-engine-per-task pattern as the other Celery tasks in this
codebase -- see app.tasks.product_pipeline's module docstring for why.
"""
from __future__ import annotations

import asyncio
import logging

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.ai.ad_copy_client import AdCopyError, AdCopyRefused, generate_ad_copy, rewrite_ad_copy
from app.ai.spend_tracker import ClaudeSpendCapExceeded
from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.models.ad_copy import AdCopyComplianceStatus
from app.repositories import ad_copy_repo, product_repo
from app.services.ad_copy_filter import check_ad_copy_compliance

logger = logging.getLogger("tasks.ad_copy")

# Distinct from the enrichment pipeline's spend-cap countdown only in that
# it reuses the exact same value -- both wait for the next UTC day's
# budget to free up, since they draw from the same shared Claude spend cap.
SPEND_CAP_RETRY_COUNTDOWN_SECONDS = 3600


class _TransientAdCopyError(Exception):
    """
    `countdown` has a default for the same pickling reason documented on
    app.tasks.product_pipeline._TransientPipelineError: Celery's result
    backend reconstructs exceptions via `cls(*self.args)`, which fails
    (silently downgrading to UnpickleableExceptionWrapper) if a
    keyword-only argument has no default.
    """

    def __init__(self, message: str, *, countdown: int = 30):
        self.countdown = countdown
        super().__init__(message)


async def _generate_compliant_ad_copy_async(product_id: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    redis_client = redis.from_url(settings.redis_url, decode_responses=True)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            try:
                product = await product_repo.get_by_id(session, product_id)
                if product is None:
                    logger.error("generate_ad_copy_for_product: product_id=%s not found", product_id)
                    return

                try:
                    draft = await generate_ad_copy(product, redis_client=redis_client, settings=settings)
                except ClaudeSpendCapExceeded as exc:
                    raise _TransientAdCopyError(
                        str(exc), countdown=SPEND_CAP_RETRY_COUNTDOWN_SECONDS
                    ) from exc
                except AdCopyRefused as exc:
                    logger.error("product_id=%s ad copy generation refused: %s", product_id, exc)
                    return
                except AdCopyError as exc:
                    raise _TransientAdCopyError(str(exc)) from exc

                headline, body = draft.headline, draft.body
                attempts = 0
                result = check_ad_copy_compliance(headline=headline, body=body)

                while not result.passed and attempts < settings.ad_copy_max_rewrite_attempts:
                    attempts += 1
                    try:
                        draft = await rewrite_ad_copy(
                            previous_headline=headline,
                            previous_body=body,
                            violated_keyword=result.matched_keyword,
                            redis_client=redis_client,
                            settings=settings,
                        )
                    except ClaudeSpendCapExceeded as exc:
                        raise _TransientAdCopyError(
                            str(exc), countdown=SPEND_CAP_RETRY_COUNTDOWN_SECONDS
                        ) from exc
                    except AdCopyRefused as exc:
                        logger.error("product_id=%s ad copy rewrite refused: %s", product_id, exc)
                        break
                    except AdCopyError as exc:
                        raise _TransientAdCopyError(str(exc)) from exc

                    headline, body = draft.headline, draft.body
                    result = check_ad_copy_compliance(headline=headline, body=body)

                compliance_status = (
                    AdCopyComplianceStatus.COMPLIANT if result.passed else AdCopyComplianceStatus.NEEDS_REVIEW
                )
                await ad_copy_repo.create_ad_copy(
                    session,
                    product_id=product.id,
                    headline=headline,
                    body=body,
                    compliance_status=compliance_status,
                    rewrite_attempts=attempts,
                    # Production bar: "no direct LLM-to-storefront path in
                    # regulated categories" -- passing the keyword filter
                    # (compliance_status) is a separate concern from
                    # having a human actually look at it. See
                    # app.models.ad_copy.AdCopy's requires_full_review docstring.
                    requires_full_review=product.requires_full_review,
                )
                logger.info(
                    "product_id=%s ad copy generated: status=%s attempts=%d requires_full_review=%s",
                    product_id,
                    compliance_status.value,
                    attempts,
                    product.requires_full_review,
                )
            finally:
                # See app.tasks.product_pipeline for why this commit is
                # required (AsyncSession does not commit on a clean exit).
                await session.commit()
    finally:
        await redis_client.aclose()
        await engine.dispose()


@celery_app.task(bind=True, max_retries=5, default_retry_delay=60)
def generate_ad_copy_for_product(self, product_id: int) -> None:
    try:
        asyncio.run(_generate_compliant_ad_copy_async(product_id))
    except _TransientAdCopyError as exc:
        raise self.retry(exc=exc, countdown=exc.countdown)
