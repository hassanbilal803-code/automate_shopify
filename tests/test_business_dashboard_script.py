"""Tests scripts/business_dashboard.py's formatting/assembly logic (fakes the DB boundary)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

import scripts.business_dashboard as script_module
from scripts.business_dashboard import _fetch_snapshot, _format_metric
from app.models.guardrail_alert import AlertSeverity
from app.services.dashboard import Metric


def test_format_metric_available_value():
    assert _format_metric(Metric(value=Decimal("0.1000"))) == "0.1000"


def test_format_metric_unavailable_value():
    formatted = _format_metric(Metric(value=None, unavailable_reason="no data yet"))
    assert formatted == "unavailable (no data yet)"


@pytest.mark.asyncio
async def test_fetch_snapshot_assembles_from_repo_calls(monkeypatch):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"
        global_ad_account_min_float_usd = 500.0

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    async def fake_count_orders_by_status(session):
        return {"confirmed": 10, "fulfilled": 5, "rto": 1}

    async def fake_count_recent_alerts(session, *, since):
        return {"critical": 1}

    monkeypatch.setattr(script_module.dashboard_repo, "count_orders_by_status", fake_count_orders_by_status)
    monkeypatch.setattr(script_module.dashboard_repo, "count_recent_alerts_by_severity", fake_count_recent_alerts)

    snapshot = await _fetch_snapshot()

    assert snapshot.total_orders == 16
    assert snapshot.rto_rate.value == Decimal("0.0625")
    assert snapshot.recent_alert_counts_by_severity == {"critical": 1}
    assert snapshot.cash_float_minimum_usd == Decimal("500.0")
    assert not snapshot.roas.is_available


def _fake_session_engine(monkeypatch):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())


class _FakeAlert:
    def __init__(self, *, id, name, severity, message, context=None):
        self.id = id
        self.name = name
        self.severity = severity
        self.message = message
        self.context = context or {}
        self.created_at = datetime(2026, 7, 9, 8, 0, tzinfo=timezone.utc)


def test_alerts_subcommand_with_no_alerts_prints_none_recorded(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_list_recent(session, *, limit):
        return []

    monkeypatch.setattr(script_module.guardrail_alert_repo, "list_recent", fake_list_recent)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "alerts"])

    script_module.main()

    assert "(none recorded)" in capsys.readouterr().out


def test_alerts_subcommand_prints_full_alert_detail(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_list_recent(session, *, limit):
        assert limit == 20
        return [
            _FakeAlert(
                id=42,
                name="whatsapp_ack_outside_session_window",
                severity=AlertSeverity.WARNING,
                message="order_id=9992 state-change ack (confirm_order) could not be sent",
                context={"order_id": 9992},
            )
        ]

    monkeypatch.setattr(script_module.guardrail_alert_repo, "list_recent", fake_list_recent)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "alerts"])

    script_module.main()

    out = capsys.readouterr().out
    assert "42" in out
    assert "whatsapp_ack_outside_session_window" in out
    assert "warning" in out
    assert "order_id=9992" in out
    assert "9992" in out


def test_alerts_subcommand_respects_custom_limit(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    captured = {}

    async def fake_list_recent(session, *, limit):
        captured["limit"] = limit
        return []

    monkeypatch.setattr(script_module.guardrail_alert_repo, "list_recent", fake_list_recent)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "alerts", "--limit", "5"])

    script_module.main()

    assert captured["limit"] == 5


def test_no_subcommand_defaults_to_snapshot(monkeypatch, capsys):
    class _FakeSettings:
        database_url = "postgresql+asyncpg://u:p@localhost/db"
        global_ad_account_min_float_usd = 500.0

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    class _FakeEngine:
        async def dispose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(script_module, "AsyncSession", lambda *a, **kw: _FakeSession())

    async def fake_count_orders_by_status(session):
        return {}

    async def fake_count_recent_alerts(session, *, since):
        return {}

    monkeypatch.setattr(script_module.dashboard_repo, "count_orders_by_status", fake_count_orders_by_status)
    monkeypatch.setattr(script_module.dashboard_repo, "count_recent_alerts_by_severity", fake_count_recent_alerts)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py"])

    script_module.main()

    assert "Business Operations Dashboard" in capsys.readouterr().out


def test_discovery_with_no_accepted_candidates_prints_none_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_count_discovered(session, *, since):
        return {}

    monkeypatch.setattr(script_module.dashboard_repo, "count_recent_discovered_products_by_origin", fake_count_discovered)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "discovery"])

    script_module.main()

    out = capsys.readouterr().out
    assert "none accepted in this window" in out


def test_discovery_with_accepted_candidates_prints_by_origin_and_total(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_count_discovered(session, *, since):
        return {"discovery:cjdropshipping": 5, "discovery:aliexpress": 2}

    monkeypatch.setattr(script_module.dashboard_repo, "count_recent_discovered_products_by_origin", fake_count_discovered)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "discovery"])

    script_module.main()

    out = capsys.readouterr().out
    assert "discovery:cjdropshipping" in out
    assert "5" in out
    assert "discovery:aliexpress" in out
    assert "TOTAL" in out
    assert "7" in out
    assert "only *accepted* candidates are counted" in out
