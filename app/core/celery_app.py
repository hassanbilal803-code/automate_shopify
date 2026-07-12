"""
Day 10: Celery app for the product enrichment/pricing/publish pipeline.

Uses Redis as both broker and result backend -- no new infra beyond what
Day 6 already stood up. `task_acks_late` + `worker_prefetch_multiplier=1`
mean a worker that crashes mid-task redelivers the task instead of losing
it, which matters once tasks call paid external APIs (AI provider, Shopify) and
we need at-least-once execution semantics, not at-most-once.

Tasks in this codebase manage their own asyncio event loop (`asyncio.run()`
per task) and their own SQLAlchemy engine/Redis client rather than reusing
the FastAPI process's cached `get_engine()`/`get_redis()` -- those are
`lru_cache`'d and an asyncpg/redis.asyncio connection is bound to the event
loop that created it. A Celery worker executes many tasks, each getting a
fresh loop via `asyncio.run()`, so reusing a cached connection across tasks
would reuse it across loops and fail. See app/tasks/product_pipeline.py.
"""
from __future__ import annotations

from celery import Celery
from celery.signals import setup_logging as celery_setup_logging_signal

from app.core.config import get_settings
from app.core.error_tracking import configure_error_tracking
from app.core.logging_config import configure_logging

settings = get_settings()


@celery_setup_logging_signal.connect
def _configure_worker_logging(**kwargs) -> None:
    # Connecting to this signal makes Celery skip its own default
    # logging setup entirely (see Celery's `setup_logging` docs) -- without
    # this, structured JSON logging only applies to the FastAPI/uvicorn
    # process (app/main.py), and the Celery worker/beat process -- where
    # nearly all of this app's real business logic and logging happens --
    # would still emit Celery's own plain-text default format.
    configure_logging()


# Same "FastAPI's app/main.py setup never runs in the worker process"
# reasoning as the logging signal above, applied to Sentry: without this,
# unhandled exceptions inside Celery tasks were never reported at all.
configure_error_tracking(settings)


celery_app = Celery(
    "shopify_automation",
    broker=settings.redis_url,
    backend=settings.redis_url,
    # `autodiscover_tasks` (Django-app convention: look for a `tasks.py`
    # submodule inside each named package) doesn't fit this layout --
    # `app/tasks/` is itself the tasks package, so autodiscovery would look
    # for the nonexistent `app.tasks.tasks` and register nothing, leaving
    # a worker that starts cleanly but rejects every task as unregistered.
    # `include` explicitly imports the module(s) defining `@celery_app.task`
    # functions when the worker starts.
    include=[
        "app.tasks.product_pipeline",
        "app.tasks.whatsapp_tasks",
        "app.tasks.ad_copy_tasks",
        "app.tasks.inventory_sync_tasks",
        "app.tasks.courier_tasks",
        "app.tasks.order_retention_tasks",
        "app.tasks.product_discovery_tasks",
        "app.tasks.supplier_order_tasks",
        "app.tasks.conversation_tasks",
        "app.tasks.product_lifecycle_tasks",
        "app.tasks.three_d_generation_tasks",
        "app.tasks.video_generation_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_default_retry_delay=30,
    task_time_limit=300,
    # Day 25 failover drill: Redis-as-broker has no consumer-disconnect
    # detection the way a real AMQP broker does -- an unacked message
    # (e.g. its worker got SIGKILLed mid-task) only gets redelivered once
    # this elapses. kombu's redis transport default is 3600s, four times
    # longer than task_time_limit above -- set explicitly so a crashed
    # worker's orphaned task is retried in minutes, not up to an hour.
    broker_transport_options={"visibility_timeout": settings.celery_visibility_timeout_seconds},
    # Day 14 [HIGH] / P0.4: the transcript retention purge runs on its own
    # schedule via Celery beat (`celery -A app.core.celery_app beat`), not
    # triggered by request traffic -- a real deletion timer needs to run
    # even on a day nothing else happens.
    beat_schedule={
        "purge-expired-whatsapp-transcripts": {
            "task": "app.tasks.whatsapp_tasks.purge_expired_whatsapp_transcripts",
            "schedule": 24 * 60 * 60,
        },
        # P0.4 [CRITICAL]: same "a real deletion timer needs to run even
        # on a day nothing else happens" reasoning as the transcript
        # purge above, applied to checkout PII on Order rows.
        "scrub-expired-order-pii": {
            "task": "app.tasks.order_retention_tasks.scrub_expired_order_pii",
            "schedule": 24 * 60 * 60,
        },
        # Day 11: fan-out inventory/price sync. Reads the interval from
        # Settings at process start rather than a bare literal, matching
        # how every other Day-N sync interval in this app is configurable.
        "sync-products-inventory": {
            "task": "app.tasks.inventory_sync_tasks.sync_all_products_inventory",
            "schedule": settings.inventory_sync_poll_interval_hours * 60 * 60,
        },
        # Day 7 [CRITICAL]-adjacent: catches a product whose enrichment
        # task enqueue was lost (broker hiccup between the webhook's DB
        # commit and its process_product_created.delay() call) -- see
        # app/tasks/product_pipeline.py's requeue_stale_pending_enrichment_products.
        "requeue-stale-pending-enrichment-products": {
            "task": "app.tasks.product_pipeline.requeue_stale_pending_enrichment_products",
            "schedule": settings.enrichment_requeue_sweep_interval_minutes * 60,
        },
        # Module 1 (autonomous product discovery): fans out to every
        # configured trend provider, scores/rejects candidates, and
        # feeds accepted ones into the existing enrichment/publish
        # pipeline -- see app/tasks/product_discovery_tasks.py.
        "discover-trending-products": {
            "task": "app.tasks.product_discovery_tasks.discover_trending_products",
            "schedule": settings.product_discovery_poll_interval_minutes * 60,
        },
        # Module 6 extension: polls CJdropshipping for placed-but-
        # untracked supplier orders, pushes tracking to Shopify, and
        # notifies the customer via WhatsApp -- see
        # app/tasks/supplier_order_tasks.py.
        "sync-supplier-tracking-numbers": {
            "task": "app.tasks.supplier_order_tasks.sync_supplier_tracking_numbers",
            "schedule": settings.supplier_order_tracking_sync_interval_hours * 60 * 60,
        },
        # Module 1 extension (post-publish lifecycle review, "Bad
        # products? -> Remove product"): pulls a discovery-sourced
        # product that's proven not to sell -- see
        # app/tasks/product_lifecycle_tasks.py.
        "review-underperforming-products": {
            "task": "app.tasks.product_lifecycle_tasks.review_underperforming_products",
            "schedule": settings.product_lifecycle_review_poll_interval_hours * 60 * 60,
        },
    },
)
