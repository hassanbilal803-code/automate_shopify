"""
Day 26 [HARDENING]: durable record of every guardrail breach (AI-provider
spend cap, stockout circuit breaker, ROAS floor, chargeback ceiling,
ad account concentration) -- see app/services/alerting.py, the single
choke point every guardrail breach flows through. Gives Day 30's
business-ops dashboard something real to read, and gives a future paging
integration (PagerDuty/Opsgenie, BLOCKED-ON-HUMAN until an account
exists) a durable source of truth independent of log retention.
"""
from __future__ import annotations

import enum

from sqlalchemy import JSON, Enum as SAEnum, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, enum_values


class AlertSeverity(str, enum.Enum):
    WARNING = "warning"
    CRITICAL = "critical"


class GuardrailAlert(TimestampMixin, Base):
    __tablename__ = "guardrail_alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Short, stable machine-readable identifier for which guardrail
    # fired (e.g. "ai_daily_spend_cap", "stockout_circuit_breaker")
    # -- not a free-text message, so a future dashboard/alert router can
    # group and filter on it reliably.
    name: Mapped[str] = mapped_column(String(100), index=True)
    severity: Mapped[AlertSeverity] = mapped_column(
        SAEnum(AlertSeverity, name="alert_severity", values_callable=enum_values)
    )
    message: Mapped[str] = mapped_column(Text())
    # Arbitrary structured context (e.g. spend_so_far/cap, product_id/stock_quantity)
    # -- kept as JSON rather than a fixed column set since different
    # guardrails carry different context.
    context: Mapped[dict] = mapped_column(JSON, default=dict)
