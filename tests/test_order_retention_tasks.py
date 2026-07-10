"""Tests the P0.4 order PII retention Celery task orchestration (fakes the DB boundary)."""
from __future__ import annotations

import asyncio

import pytest

from app.tasks import order_retention_tasks as tasks_module


class _FakeSettings:
    database_url = "postgresql+asyncpg://u:p@localhost/db"
    order_pii_retention_days = 180


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def commit(self):
        pass


class _FakeEngine:
    async def dispose(self):
        pass


@pytest.fixture(autouse=True)
def _wire_common(monkeypatch):
    monkeypatch.setattr(tasks_module, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(tasks_module, "create_async_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(tasks_module, "AsyncSession", lambda *a, **kw: _FakeSession())


def test_scrub_task_passes_configured_retention_days_and_returns_count(monkeypatch):
    captured = {}

    async def fake_scrub(session, *, retention_days):
        captured["retention_days"] = retention_days
        return 3

    monkeypatch.setattr(tasks_module.order_repo, "scrub_expired_order_pii", fake_scrub)

    result = tasks_module.scrub_expired_order_pii()

    assert result == 3
    assert captured["retention_days"] == 180


def test_scrub_async_helper_returns_repo_result(monkeypatch):
    async def fake_scrub(session, *, retention_days):
        return 0

    monkeypatch.setattr(tasks_module.order_repo, "scrub_expired_order_pii", fake_scrub)

    result = asyncio.run(tasks_module._scrub_expired_order_pii_async())
    assert result == 0
