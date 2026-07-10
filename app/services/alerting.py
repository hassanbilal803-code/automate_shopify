"""
Day 26 [HARDENING]: the credential-free half of "alerting/paging wired to
error tracker and circuit breakers." Actually paging a human (PagerDuty,
Opsgenie, or similar) needs a real account and is BLOCKED-ON-HUMAN --
see STATUS.md. What's buildable now is making sure every guardrail
breach in app/services/guardrails.py flows through one place: a
structured, correctly-severity-tagged log event, plus a durable
Postgres row when a session is available. Wiring in a real paging
integration later becomes a one-line change to `_log` below, not an
audit of every guardrail call site.

Not I/O-coupled to a specific caller's shape: some call sites (e.g.
app.ai.spend_tracker.assert_within_spend_cap) don't have a DB session at
the point a guardrail trips, so `session` is optional -- callers without
one still get the structured log, just not the durable row.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.guardrail_alert import AlertSeverity
from app.repositories import guardrail_alert_repo

logger = logging.getLogger("guardrails.alerting")


def _log(severity: AlertSeverity, name: str, message: str, context: dict[str, Any]) -> None:
    log_fn = logger.critical if severity == AlertSeverity.CRITICAL else logger.warning
    log_fn("guardrail_alert name=%s severity=%s message=%s context=%s", name, severity.value, message, context)


async def record_guardrail_alert(
    *,
    name: str,
    severity: AlertSeverity,
    message: str,
    session: AsyncSession | None = None,
    **context: Any,
) -> None:
    """
    Call this at the exact point a guardrail in app/services/guardrails.py
    trips, not after the fact -- `name` should be a short, stable,
    machine-readable identifier (e.g. "claude_daily_spend_cap"), not a
    restatement of `message`, so a future dashboard/alert router can
    group on it reliably. Extra keyword arguments become the alert's
    structured `context` (e.g. spend_so_far=..., cap=...).
    """
    _log(severity, name, message, context)

    if session is not None:
        await guardrail_alert_repo.create_alert(session, name=name, severity=severity, message=message, context=context)
