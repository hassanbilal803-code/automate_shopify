"""
Day 6: Cloud Infrastructure Shell.

/health checks real dependencies (Postgres, Redis) rather than always
returning 200 — a health check that can't fail is not one a load
balancer or on-call engineer can trust.
"""
from __future__ import annotations

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse

from app.core.config import get_settings
from app.core.db import check_database_connection
from app.core.error_tracking import configure_error_tracking
from app.core.logging_config import configure_logging
from app.core.redis_client import get_redis
from app.webhooks import shopify, whatsapp

configure_logging()

settings = get_settings()

configure_error_tracking(settings)

app = FastAPI(title="Shopify Dual-Market Automation", version="0.1.0")

app.include_router(shopify.router)
app.include_router(whatsapp.router)


@app.get("/health")
async def health_check():
    db_ok = await check_database_connection()

    redis_ok = True
    try:
        redis_client = get_redis()
        await redis_client.ping()
    except Exception:
        redis_ok = False

    healthy = db_ok and redis_ok
    payload = {
        "status": "ok" if healthy else "degraded",
        "database": "ok" if db_ok else "unreachable",
        "redis": "ok" if redis_ok else "unreachable",
        "environment": settings.environment,
    }
    status_code = status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(content=payload, status_code=status_code)
