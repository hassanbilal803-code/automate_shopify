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


def test_supplier_orders_subcommand_prints_state_counts(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_count_supplier_orders(session, *, since):
        return {"placed": 3, "tracked": 1, "failed": 2}

    monkeypatch.setattr(
        script_module.dashboard_repo, "count_supplier_order_line_items_by_state", fake_count_supplier_orders
    )
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "supplier-orders"])

    script_module.main()

    out = capsys.readouterr().out
    assert "placed" in out and "3" in out
    assert "tracked" in out and "1" in out
    assert "failed" in out and "2" in out


def test_failed_jobs_subcommand_prints_all_four_counts(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_enrichment_failed(session):
        return 4

    async def fake_pending_review_products(session):
        return 2

    async def fake_pending_review_ad_copy(session):
        return 1

    async def fake_supplier_order_failures(session):
        return 3

    monkeypatch.setattr(script_module.dashboard_repo, "count_enrichment_failed_products", fake_enrichment_failed)
    monkeypatch.setattr(script_module.dashboard_repo, "count_pending_review_products", fake_pending_review_products)
    monkeypatch.setattr(script_module.dashboard_repo, "count_pending_review_ad_copy", fake_pending_review_ad_copy)
    monkeypatch.setattr(script_module.dashboard_repo, "count_supplier_order_failures", fake_supplier_order_failures)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "failed-jobs"])

    script_module.main()

    out = capsys.readouterr().out
    assert "4" in out
    assert "2" in out
    assert "1" in out
    assert "3" in out


def test_ai_usage_subcommand_prints_spend_vs_cap(monkeypatch, capsys):
    class _FakeSettings:
        redis_url = "redis://localhost:6379/0"
        claude_daily_spend_cap_usd = 25.0

    class _FakeRedisClient:
        async def get(self, key):
            return "5.50"

        async def aclose(self):
            pass

    monkeypatch.setattr(script_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(script_module.redis, "from_url", lambda *a, **kw: _FakeRedisClient())
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "ai-usage"])

    script_module.main()

    out = capsys.readouterr().out
    assert "5.50" in out
    assert "25.0" in out or "25" in out
    assert "22.0" in out  # utilization percentage (5.50 / 25.0 * 100)


def test_whatsapp_subcommand_prints_direction_counts_and_routed_to_human(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_count_by_direction(session, *, since):
        return {"inbound": 4, "outbound": 6}

    async def fake_count_routed(session, *, since):
        return 2

    async def fake_count_ai_answered(session, *, since):
        return 3

    monkeypatch.setattr(script_module.whatsapp_repo, "count_recent_messages_by_direction", fake_count_by_direction)
    monkeypatch.setattr(script_module.whatsapp_repo, "count_recent_routed_to_human", fake_count_routed)
    monkeypatch.setattr(script_module.whatsapp_repo, "count_recent_ai_answered", fake_count_ai_answered)
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "whatsapp"])

    script_module.main()

    out = capsys.readouterr().out
    assert "inbound" in out and "4" in out
    assert "outbound" in out and "6" in out
    assert "routed_to_human" in out and "2" in out
    assert "answered_by_ai" in out and "3" in out


def test_workers_subcommand_with_no_worker_reachable_prints_hint(monkeypatch, capsys):
    class _FakeInspector:
        def active(self):
            return None

        def registered(self):
            return None

    class _FakeControl:
        def inspect(self, timeout=2.0):
            return _FakeInspector()

    class _FakeCeleryApp:
        control = _FakeControl()

    import app.core.celery_app as celery_app_module

    monkeypatch.setattr(celery_app_module, "celery_app", _FakeCeleryApp())
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "workers"])

    script_module.main()

    out = capsys.readouterr().out
    assert "no worker reachable" in out


def test_workers_subcommand_with_active_worker_prints_task_detail(monkeypatch, capsys):
    class _FakeInspector:
        def active(self):
            return {"worker1@host": [{"name": "app.tasks.product_pipeline.process_product_created", "id": "abc123"}]}

        def registered(self):
            return {"worker1@host": ["app.tasks.product_pipeline.process_product_created"]}

    class _FakeControl:
        def inspect(self, timeout=2.0):
            return _FakeInspector()

    class _FakeCeleryApp:
        control = _FakeControl()

    import app.core.celery_app as celery_app_module

    monkeypatch.setattr(celery_app_module, "celery_app", _FakeCeleryApp())
    monkeypatch.setattr(script_module.sys, "argv", ["business_dashboard.py", "workers"])

    script_module.main()

    out = capsys.readouterr().out
    assert "worker1@host" in out
    assert "active tasks:     1" in out
    assert "process_product_created" in out
