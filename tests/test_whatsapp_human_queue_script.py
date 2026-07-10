"""Tests scripts/whatsapp_human_queue.py's CLI wiring (fakes the underlying async functions)."""
from __future__ import annotations

import pytest

import scripts.whatsapp_human_queue as script_module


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


def test_list_with_nothing_pending_prints_empty_message(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    async def fake_list_pending(session, *, limit):
        return []

    monkeypatch.setattr(script_module.whatsapp_repo, "list_pending_human_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py", "list"])

    script_module.main()

    assert "No WhatsApp replies currently awaiting human review" in capsys.readouterr().out


def test_list_with_pending_entries_prints_each_one(monkeypatch, capsys):
    _fake_session_engine(monkeypatch)

    from datetime import datetime, timezone

    class _FakeEntry:
        order_id = 555
        phone = "+923001234567"
        confidence = 0.42
        created_at = datetime(2026, 7, 9, 12, 0, tzinfo=timezone.utc)
        body = "maybe cancel? not sure"

    async def fake_list_pending(session, *, limit):
        return [_FakeEntry()]

    monkeypatch.setattr(script_module.whatsapp_repo, "list_pending_human_review", fake_list_pending)
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py", "list"])

    script_module.main()

    out = capsys.readouterr().out
    assert "555" in out
    assert "+923001234567" in out
    assert "0.42" in out
    assert "maybe cancel? not sure" in out
    assert "resolve <order_id> confirm" in out


def test_resolve_confirm_invokes_orchestration_with_confirm_order(monkeypatch, capsys):
    captured = {}

    async def fake_resolve(order_id, *, action):
        captured["order_id"] = order_id
        captured["action"] = action
        return f"order_id={order_id} resolved as {action} by human review"

    monkeypatch.setattr(script_module, "resolve_human_reviewed_order_async", fake_resolve)
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py", "resolve", "555", "confirm"])

    script_module.main()

    assert captured["order_id"] == 555
    assert captured["action"] == "confirm_order"
    assert "resolved as confirm_order" in capsys.readouterr().out


def test_resolve_cancel_invokes_orchestration_with_cancel_order(monkeypatch, capsys):
    captured = {}

    async def fake_resolve(order_id, *, action):
        captured["order_id"] = order_id
        captured["action"] = action
        return f"order_id={order_id} resolved as {action} by human review"

    monkeypatch.setattr(script_module, "resolve_human_reviewed_order_async", fake_resolve)
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py", "resolve", "555", "cancel"])

    script_module.main()

    assert captured["action"] == "cancel_order"


def test_resolve_rejects_invalid_action_choice(monkeypatch, capsys):
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py", "resolve", "555", "delete"])

    with pytest.raises(SystemExit) as exc_info:
        script_module.main()

    assert exc_info.value.code != 0


def test_missing_command_exits_nonzero(monkeypatch):
    monkeypatch.setattr(script_module.sys, "argv", ["whatsapp_human_queue.py"])

    with pytest.raises(SystemExit) as exc_info:
        script_module.main()

    assert exc_info.value.code != 0
