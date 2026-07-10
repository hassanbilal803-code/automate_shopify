"""
Tests app/services/alerting.py: the single choke point every guardrail
breach flows through -- correct log severity, correct persistence
behavior with/without a DB session.
"""
from __future__ import annotations

import logging

import pytest

from app.models.guardrail_alert import AlertSeverity
from app.services.alerting import record_guardrail_alert


@pytest.mark.asyncio
async def test_critical_alert_logs_at_critical_level(caplog):
    with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
        await record_guardrail_alert(
            name="claude_daily_spend_cap",
            severity=AlertSeverity.CRITICAL,
            message="Claude daily spend cap exceeded",
            spend_so_far="25.00",
            cap="25.00",
        )

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.CRITICAL
    assert "claude_daily_spend_cap" in record.message
    assert "critical" in record.message


@pytest.mark.asyncio
async def test_warning_alert_logs_at_warning_level(caplog):
    with caplog.at_level(logging.WARNING, logger="guardrails.alerting"):
        await record_guardrail_alert(
            name="stockout_circuit_breaker",
            severity=AlertSeverity.WARNING,
            message="product went out of stock",
            product_id=42,
        )

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    assert "stockout_circuit_breaker" in record.message


@pytest.mark.asyncio
async def test_no_session_does_not_persist(monkeypatch):
    import app.services.alerting as alerting_module

    calls = []

    async def fake_create_alert(session, **kwargs):
        calls.append((session, kwargs))

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    await record_guardrail_alert(
        name="claude_daily_spend_cap",
        severity=AlertSeverity.CRITICAL,
        message="cap exceeded",
    )

    assert calls == []


@pytest.mark.asyncio
async def test_session_provided_persists_with_correct_fields(monkeypatch):
    import app.services.alerting as alerting_module

    calls = []

    async def fake_create_alert(session, **kwargs):
        calls.append((session, kwargs))

    monkeypatch.setattr(alerting_module.guardrail_alert_repo, "create_alert", fake_create_alert)

    fake_session = object()
    await record_guardrail_alert(
        name="stockout_circuit_breaker",
        severity=AlertSeverity.WARNING,
        message="product went out of stock",
        session=fake_session,
        product_id=42,
        stock_quantity=0,
    )

    assert len(calls) == 1
    session_arg, kwargs = calls[0]
    assert session_arg is fake_session
    assert kwargs["name"] == "stockout_circuit_breaker"
    assert kwargs["severity"] == AlertSeverity.WARNING
    assert kwargs["message"] == "product went out of stock"
    assert kwargs["context"] == {"product_id": 42, "stock_quantity": 0}
