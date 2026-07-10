"""
Day 6 / Day 26 [CRITICAL]: error tracking (Sentry).

Must be called from both the FastAPI process (app/main.py) and the
Celery worker/beat process (app/core/celery_app.py) -- same class of gap
as app/core/logging_config.py. `sentry_sdk.init()` only reports
exceptions raised in the process that actually called it; Celery never
imports app.main, so before this, an unhandled exception inside any
Celery task (which is where nearly all of this app's real business
logic runs -- the product pipeline, WhatsApp sends, courier bookings,
ad copy generation, inventory sync, retention purges) was never sent to
Sentry at all, only exceptions in the FastAPI request path were.

`sentry_sdk.init()` auto-enables its default integrations (including
CeleryIntegration) when the corresponding package is importable, so no
extra config is needed here beyond calling init() in the worker process
too.
"""
from __future__ import annotations

from app.core.config import Settings


def configure_error_tracking(settings: Settings) -> None:
    if not settings.sentry_dsn:
        return

    import sentry_sdk

    sentry_sdk.init(dsn=settings.sentry_dsn, environment=settings.environment, traces_sample_rate=0.1)
